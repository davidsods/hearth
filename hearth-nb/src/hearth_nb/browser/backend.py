"""Browser backends: fake for tests/eval and optional Playwright on macOS (HEA-227)."""

from __future__ import annotations

import re
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from hearth_nb.browser.content import cap_browser_visible_text
from hearth_nb.browser.egress_log import log_browser_request_host
from hearth_nb.browser.profile import (
    new_ephemeral_browser_profile_dir,
    remove_ephemeral_browser_profile_dir,
)
from hearth_nb.browser.route_policy import (
    cancel_browser_download,
    close_unexpected_page,
    dispatch_browser_route,
)
from hearth_nb.browser.scope import READ_ONLY_NAVIGATION_REFUSAL, BrowserHostScope
from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message

_NAV_TIMEOUT_MS = 25_000
_MAX_PAGE_BYTES = 2_000_000

_TEST_BACKEND: BrowserBackend | None = None


@dataclass
class BrowserPageState:
    url: str
    html: str = ""
    text: str = ""
    # Absolute anchor hrefs as the browser resolved them (None: derive from ``html``).
    resolved_links: tuple[str, ...] | None = None


# Content of these elements is inert or raw text in a browser (template contents are
# a detached fragment; noscript is raw text with scripting on; svg/math are foreign),
# so a <base> or <a> inside them never affects navigation (HEA-285).
_INERT_TAGS = frozenset(
    {"template", "noscript", "svg", "math", "textarea", "title", "xmp", "iframe", "noembed", "noframes"}
)


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.base_href: str | None = None
        self._href: str | None = None
        self._parts: list[str] = []
        self._inert: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in _INERT_TAGS:
            self._inert.append(tag.lower())
            return
        if self._inert:
            return
        if tag.lower() == "base" and self.base_href is None:
            # Browsers resolve relative links against the first <base href> (HEA-285).
            for key, value in attrs:
                if key.lower() == "href" and value is not None:
                    self.base_href = value.strip()
                    break
            return
        if tag.lower() != "a":
            return
        self._href = None
        self._parts = []
        for key, value in attrs:
            if key.lower() == "href" and value:
                self._href = value.strip()
                break

    def handle_data(self, data: str) -> None:
        if self._href is not None and not self._inert:
            self._parts.append(data)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in _INERT_TAGS:
            return  # self-closing (<svg/>): nothing inside to ignore
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._inert:
            if tag.lower() == self._inert[-1]:
                self._inert.pop()
            return
        if tag.lower() == "a" and self._href:
            text = " ".join("".join(self._parts).split())
            self.links.append((self._href, text))
            self._href = None
            self._parts = []


def _redirect_chain_urls(response: Any) -> list[str]:
    """URLs of the redirect chain that produced ``response`` (first .. last request)."""
    request = getattr(response, "request", None) if response is not None else None
    urls: list[str] = []
    while request is not None and len(urls) < 32:
        urls.append(str(getattr(request, "url", "") or ""))
        request = getattr(request, "redirected_from", None)
    urls.reverse()
    return urls


def visible_text_from_html(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return cap_browser_visible_text(text)


def extract_links(url: str, html: str) -> list[tuple[str, str]]:
    parser = _LinkParser()
    try:
        parser.feed(html or "")
    except Exception:  # noqa: BLE001
        return []
    base: str | None = url
    if parser.base_href is not None:
        base = urljoin(url, parser.base_href)
        if urlparse(base).scheme not in {"http", "https"}:
            base = None  # unusable <base href>: drop relative links rather than guess
    out: list[tuple[str, str]] = []
    for href, label in parser.links:
        if not href or href.startswith("#"):
            continue
        if base is None:
            if not urlparse(href).scheme:
                continue
            absolute = href
        else:
            absolute = urljoin(base, href)
        parsed = urlparse(absolute)
        if parsed.scheme not in {"http", "https"}:
            continue
        out.append((absolute, label))
    return out


class BrowserBackend(ABC):
    @abstractmethod
    async def open_url(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        ...

    @abstractmethod
    async def close(self) -> None:
        ...


class FakeBrowserBackend(BrowserBackend):
    def __init__(self, *, fixtures: dict[str, str] | None = None, post_blocks: int = 0) -> None:
        self._fixtures = dict(fixtures or {})
        self._post_blocks = post_blocks
        self.page: BrowserPageState | None = None

    async def open_url(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        if self._post_blocks:
            self._post_blocks -= 1
            return READ_ONLY_NAVIGATION_REFUSAL
        err = scope.note_open(url, tool=tool)
        if err:
            return err
        host = host_from_https_url(url)
        if host:
            log_browser_request_host(tool, host)
        html = ""
        for key, body in self._fixtures.items():
            if key and key in url:
                html = body
                break
        if not html:
            html = f"<html><body><p>No fixture for {url}</p></body></html>"
        text = visible_text_from_html(html)
        self.page = BrowserPageState(url=url, html=html, text=text)
        return self.page

    async def close(self) -> None:
        self.page = None


class PlaywrightBrowserBackend(BrowserBackend):
    def __init__(self) -> None:
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self.page: BrowserPageState | None = None
        self._active_tool = "browser_open"
        self._scope: BrowserHostScope | None = None
        self._route_policy_installed = False
        self._popup_handler_installed = False
        self._primary_adopt_next_page = False
        self._profile_dir: Path | None = None

    async def _ensure(self) -> str | None:
        if sys.platform != "darwin":
            return "TOOL_ERROR: Playwright browser requires macOS."
        try:
            from playwright.async_api import async_playwright  # type: ignore[import-not-found]
        except ImportError:
            return (
                "TOOL_ERROR: Playwright is not installed. "
                "Install hearth-nb with the browser extra on macOS."
            )
        if self._playwright is None:
            self._profile_dir = new_ephemeral_browser_profile_dir()
            from hearth_nb.http_egress import egress_http_proxy_url

            self._playwright = await async_playwright().start()
            launch_kwargs: dict[str, object] = {
                "user_data_dir": str(self._profile_dir),
                "headless": True,
                "viewport": {"width": 1280, "height": 720},
                "accept_downloads": False,
                "service_workers": "block",
            }
            proxy_url = egress_http_proxy_url()
            if proxy_url is not None:
                launch_kwargs["proxy"] = {"server": proxy_url}
            self._browser = await self._playwright.chromium.launch_persistent_context(
                **launch_kwargs,
            )
            self._context = self._browser
            await self._install_route_policy()
            stale_pages = list(self._context.pages)
            self._page = await self._new_primary_page()
            for page in stale_pages:
                if page is not self._page:
                    await close_unexpected_page(page, primary_page=self._page)
            await self._install_popup_page_handler()
        return None

    def _tool_name(self) -> str:
        return self._active_tool

    def _wire_page_handlers(self, page: Any) -> None:
        async def _on_download(download: Any) -> None:
            await cancel_browser_download(download)

        page.on("download", _on_download)

    async def _install_route_policy(self) -> None:
        if self._context is None or self._route_policy_installed:
            return

        async def _route(route: Any, request: Any) -> None:
            await dispatch_browser_route(
                route,
                request,
                scope=self._scope,
                tool=self._tool_name(),
            )

        await self._context.route("**/*", _route)
        self._route_policy_installed = True

    async def _install_popup_page_handler(self) -> None:
        if self._context is None or self._popup_handler_installed:
            return

        async def _on_page(page: Any) -> None:
            if self._primary_adopt_next_page:
                self._page = page
                self._wire_page_handlers(page)
                return
            await close_unexpected_page(page, primary_page=self._page)
            if page is not self._page:
                return
            self._wire_page_handlers(page)

        self._context.on("page", _on_page)
        self._popup_handler_installed = True

    async def _new_primary_page(self) -> Any:
        assert self._context is not None
        self._primary_adopt_next_page = True
        try:
            page = await self._context.new_page()
        finally:
            self._primary_adopt_next_page = False
        if self._page is not page:
            self._page = page
            self._wire_page_handlers(page)
        return page

    def _primary_page_closed(self) -> bool:
        if self._page is None:
            return True
        is_closed = getattr(self._page, "is_closed", None)
        if callable(is_closed):
            try:
                return bool(is_closed())
            except Exception:  # noqa: BLE001
                return True
        return False

    async def _ensure_primary_page(self) -> str | None:
        boot = await self._ensure()
        if boot:
            return boot
        if self._context is None:
            return "TOOL_ERROR: browser_open failed (no context)"
        if self._primary_page_closed():
            await self._new_primary_page()
        return None

    @staticmethod
    def _looks_like_closed_page_error(exc: BaseException) -> bool:
        name = type(exc).__name__
        if name == "TargetClosedError":
            return True
        text = str(exc).lower()
        return "target closed" in text or "has been closed" in text

    async def _goto_with_recovery(self, url: str) -> Any:
        assert self._context is not None
        last_exc: BaseException | None = None
        for _ in range(2):
            if self._primary_page_closed():
                await self._new_primary_page()
            assert self._page is not None
            try:
                return await self._page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=_NAV_TIMEOUT_MS,
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if not self._looks_like_closed_page_error(exc):
                    raise
        assert last_exc is not None
        raise last_exc

    async def open_url(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        self._active_tool = tool
        self._scope = scope
        err = scope.note_open(url, tool=tool)
        if err:
            return page_fetch_failed_tool_message(url)
        # HEA-285: any failure below (startup, navigation, capture) returns an error so
        # the caller clears the scope's transient state; ``self.page`` is only replaced
        # once the page is fully captured.
        try:
            boot = await self._ensure_primary_page()
            if boot:
                return boot
            assert self._page is not None
            response = await self._goto_with_recovery(url)
            if response is not None and response.status >= 400:
                return page_fetch_failed_tool_message(url)
            final_url = str(self._page.url or url)
            # Playwright follows redirects without routing them, so check the whole
            # chain (cap, https, link-hop downgrade) after the fact and fail closed.
            if not scope.note_redirect_chain(tool, [*_redirect_chain_urls(response), final_url]):
                await self._blank_page()
                return page_fetch_failed_tool_message(url)
            html = await self._page.content()
            if len(html.encode("utf-8", errors="ignore")) > _MAX_PAGE_BYTES:
                html = html[:_MAX_PAGE_BYTES]
            text = await self._page.inner_text("body")
            text = cap_browser_visible_text(str(text or visible_text_from_html(html)))
            # Authorize link-follows against the hrefs Chromium resolved (honors the
            # real <base>, ignores inert <template> content).
            resolved = await self._page.eval_on_selector_all(
                "a[href]", "els => els.map(e => e.href)"
            )
        except Exception as exc:  # noqa: BLE001
            del exc
            return page_fetch_failed_tool_message(url)
        links = tuple(
            str(h) for h in (resolved or []) if urlparse(str(h)).scheme in {"http", "https"}
        )
        self.page = BrowserPageState(url=final_url, html=html, text=text, resolved_links=links)
        return self.page

    async def _blank_page(self) -> None:
        try:
            if self._page is not None:
                await self._page.goto("about:blank")
        except Exception:  # noqa: BLE001
            pass

    async def close(self) -> None:
        try:
            if self._context is not None:
                await self._context.close()
            if self._playwright is not None:
                await self._playwright.stop()
        finally:
            remove_ephemeral_browser_profile_dir(self._profile_dir)
            self._profile_dir = None
            self._context = None
            self._browser = None
            self._playwright = None
            self._page = None
            self.page = None
            self._route_policy_installed = False
            self._popup_handler_installed = False
            self._primary_adopt_next_page = False


async def get_browser_backend() -> BrowserBackend:
    if _TEST_BACKEND is not None:
        return _TEST_BACKEND
    return PlaywrightBrowserBackend()


def set_browser_backend_for_tests(backend: BrowserBackend | None) -> None:
    global _TEST_BACKEND
    _TEST_BACKEND = backend


def reset_browser_backend_for_tests() -> None:
    set_browser_backend_for_tests(None)


async def ensure_browser_page(
    backend: BrowserBackend,
    *,
    tool: str,
    scope: BrowserHostScope,
    url: str | None,
) -> BrowserPageState | str:
    existing = getattr(backend, "page", None)
    if existing is not None and not url:
        return existing
    if not url:
        return "TOOL_ERROR: browser_open must run before other browser tools"
    committed = False
    try:
        state = await backend.open_url(url, tool=tool, scope=scope)
        if isinstance(state, BrowserPageState):
            # HEA-285: only links on the page the browser last returned are followable.
            if state.resolved_links is not None:
                hrefs = list(state.resolved_links)
            else:
                hrefs = [href for href, _ in extract_links(state.url, state.html)]
            scope.note_page(state.url, hrefs)
            committed = True
        return state
    finally:
        if not committed:
            # Every failed exit (error result or exception) fails closed: no followable
            # links, no in-flight host, and no half-committed page.
            scope.note_open_failed()
            if url and isinstance(getattr(backend, "page", None), BrowserPageState):
                if backend.page is not existing:
                    backend.page = None  # type: ignore[attr-defined]