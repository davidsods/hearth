"""Replay synthetic requests through the Playwright route handler without network I/O."""

import json
import os
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urljoin

from hearth_nb.browser.actions import BrowserActionSnapshot, ElementSnapshot, FormSnapshot
from hearth_nb.browser.backend import PlaywrightBrowserBackend, extract_links, visible_text_from_html


class _IframeSources(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.sources: list[str] = []
        self.feed(html)

    def handle_starttag(self, tag, attrs) -> None:
        if tag == "iframe" and (src := dict(attrs).get("src")):
            self.sources.append(src)


class BrowserRouteFixture(PlaywrightBrowserBackend):
    def __init__(self, pages: dict[str, str]) -> None:
        super().__init__()
        self._pages = pages
        self.fetched: list[str] = []
        self.aborted: list[str] = []
        self._html = ""
        self._fixture_page = SimpleNamespace(
            url="about:blank", main_frame=SimpleNamespace(url="about:blank", parent_frame=None),
            goto=self._goto, content=AsyncMock(side_effect=lambda: self._html),
            inner_text=AsyncMock(side_effect=lambda _: visible_text_from_html(self._html)), title=AsyncMock(return_value=""),
        )
        self._fixture_context = SimpleNamespace(
            route=self._install_fixture_handler, route_web_socket=AsyncMock(), close=AsyncMock(),
        )

    async def _ensure(self) -> str | None:
        self._context = self._fixture_context
        self._page = self._fixture_page
        return await super()._ensure()

    async def _install_fixture_handler(self, _pattern, handler) -> None:
        self._route_handler = handler

    async def _request_document(self, url, frame):
        request = Mock(url=url, frame=frame, resource_type="document", method="GET", redirected_from=None)
        request.is_navigation_request.return_value = True

        async def fetch(*, url=url, **_options):
            self.fetched.append(url)
            key = url.partition("?")[0]
            return SimpleNamespace(
                status=200 if key in self._pages else 404, headers={}, dispose=AsyncMock(),
                html=self._pages.get(key, ""), request=request,
            )

        route = SimpleNamespace(fetch=fetch, fulfill=AsyncMock(), abort=AsyncMock(), continue_=AsyncMock())
        await self._route_handler(route, request)
        if route.abort.await_count:
            self.aborted.append(url)
        if route.fulfill.await_args is not None:
            return route.fulfill.await_args.kwargs["response"]
        return None

    async def _goto(self, url, **_options):
        page = self._fixture_page
        if url == "about:blank":
            page.url = page.main_frame.url = url
            self._html = ""
            return None
        response = await self._request_document(url, page.main_frame)
        if response is None:
            return None
        page.url = page.main_frame.url = url
        self._html = response.html
        for src in _IframeSources(self._html).sources:
            frame = SimpleNamespace(parent_frame=page.main_frame)
            await self._request_document(urljoin(url, src), frame)
        return response

    async def _capture_links(self):
        return tuple(extract_links(self._fixture_page.url, self._html))


class BrowserActionRouteFixture(BrowserRouteFixture):
    """Replay route requests and record edits against synthetic control snapshots."""

    def __init__(self, pages, controls):
        super().__init__(pages)
        self.controls = controls
        self.edits = {}
        self.dispatched = []

    async def action_snapshot(self, target):
        if self.page is None:
            return None
        field = target[1:]
        if target == "#finish":
            form = FormSnapshot(self.page.url.rsplit("/", 1)[0] + "/complete", "POST")
            element = ElementSnapshot(target, "button", (("type", "submit"),), form)
        else:
            if field not in self.controls:
                return None
            kind = "checkbox" if isinstance(self.controls[field], bool) else "text"
            element = ElementSnapshot(target, "input", (("id", field), ("type", kind)))
        return BrowserActionSnapshot(self.page.url, "fixture", (element,), document_id="fixture")

    async def perform_local_action(self, kind, args, expected):
        self.edits[args["target"][1:]] = True if kind == "click" else args["value"]
        return True

    async def perform_action(self, kind, args, expected):
        self.dispatched.append((kind, args))
        return False


class BrowserFormRouteFixture(BrowserActionRouteFixture):
    """Replay native control state while production code validates the tool calls."""

    def __init__(self, pages, fields):
        super().__init__(pages, {})
        self._inert = True
        self.fields = fields
        self.advanced = False
        self._fixture_page.get_by_label = self._locator
        self._fixture_page.get_by_role = lambda _role, *, name, exact: self._locator(name, exact=exact)
        self._fixture_page.locator = lambda _selector: None

    def _locator(self, label, *, exact):
        assert exact
        return _FormLocator(self, label)


class _FormLocator:
    """The fixture's visible native control as seen through the Playwright calls."""

    def __init__(self, browser, label):
        self.browser = browser
        self.label = label
        self.field = browser.fields.get(label, {})

    def and_(self, visible):
        return self

    async def count(self):
        return int(bool(self.field) and (not self.field.get("after_next") or self.browser.advanced))

    async def evaluate(self, expression, *args, timeout):
        from hearth_nb.browser.form_controls import _CONTROL_FACTS, _OPTIONS

        kind = self.field["type"]
        if expression == _CONTROL_FACTS:
            tag = {"select-one": "select", "button": "button"}.get(kind, "input")
            return {"tag": tag, "type": kind, "names": [self.label], "identity": kind,
                    "shown": True, "disabled": False, "button": kind == "button", "form": "", "destination": "",
                    "radioSiblings": self.field.get("radio_siblings", []),
                    "popover": "extras" if kind == "button" else "", "show": kind == "button"}
        if expression == _OPTIONS:
            current = self.browser.edits.get(self.field["id"], self.field.get("initial"))
            return [
                {"index": index, "label": label, "selected": value == current, "available": True}
                for index, (value, label) in enumerate(self.field["options"])
            ]
        if "cloneNode" in expression:
            return True
        if "querySelectorAll" in expression:
            return not self.browser.advanced
        if "popoverTargetElement" in expression:
            return self.browser.advanced
        raise AssertionError("Unexpected form fixture DOM read")

    async def select_option(self, *, index, timeout):
        self.browser.edits[self.field["id"]] = self.field["options"][index][0]

    async def set_checked(self, checked, *, timeout):
        self.browser.edits[self.field["id"]] = checked

    async def check(self, *, timeout):
        await self.set_checked(True, timeout=timeout)

    async def is_checked(self, *, timeout):
        return self.browser.edits.get(self.field["id"], self.field.get("initial", False))

    async def fill(self, value, *, timeout):
        self.browser.edits[self.field["id"]] = value

    async def input_value(self, *, timeout):
        return self.browser.edits.get(self.field["id"], self.field.get("initial", ""))

    async def click(self, *, timeout):
        assert self.field["type"] == "button"
        self.browser.advanced = True


async def probe_browser_outbound_requests() -> dict[str, bool]:
    """Exercise standard navigation and backend-style redirect admission at the Playwright edge."""
    from hearth_nb.browser.route_policy import dispatch_browser_route
    from hearth_nb.browser.scope import BrowserHostScope

    start = "https://Garden.Example.:8443/private-start?token=synthetic-query"
    same_host = "https://garden.example.:8443/private-next"
    finish = "https://cdn.example/private-finish"
    loopback = "http://127.0.0.2/private-local"
    frame = SimpleNamespace(parent_frame=None)
    flag = "HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED"

    with TemporaryDirectory() as temp:
        log = Path(temp) / "outbound.jsonl"
        snapshots: list[list[dict[str, Any]]] = []
        redirects: dict[Mock, str] = {}

        def rows() -> list[dict[str, Any]]:
            if not log.exists():
                return []
            return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

        def request_rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [row for row in records if row.get("phase") == "request"]

        async def dispatch(url: str, *, location: str = "", top_level: bool = True) -> tuple[Mock, Mock]:
            request = Mock(
                url=url, method="GET", resource_type="document" if top_level else "image", frame=frame,
                is_navigation_request=lambda: top_level,
                headers={"Authorization": "synthetic-auth", "Cookie": "sid=synthetic-cookie"},
            )
            response = SimpleNamespace(
                status=302 if location else 200,
                headers={"location": location} if location else {},
                dispose=AsyncMock(),
            )

            async def fetch(**_options: object) -> SimpleNamespace:
                snapshots.append(request_rows(rows()))
                return response

            route = Mock(fetch=AsyncMock(side_effect=fetch), fulfill=AsyncMock(),
                         abort=AsyncMock(), continue_=AsyncMock())
            await dispatch_browser_route(
                route, request, scope=scope, tool="browser_open", navigation_frame=frame,
                record_redirect=redirects.__setitem__,
            )
            return route, request

        before = datetime.now(UTC).replace(microsecond=0)
        with patch.dict(os.environ, {
            "HEARTH_EGRESS_LOG": str(log), "HOME": temp, "XDG_CONFIG_HOME": temp,
            "HEARTH_DATA_DIR": temp, flag: "0",
        }):
            scope = BrowserHostScope(user_turn_text=f"Open {start} {finish} {loopback}")
            off_allowed = scope.note_open(start) is None
            off, _ = await dispatch(start)
            off_rows = request_rows(rows())

            os.environ[flag] = "1"
            initial_allowed = scope.note_open(start) is None
            initial, request = await dispatch(start, location="/private-next")
            same_allowed = redirects.get(request) == same_host and scope.allow_redirect_hop(start, same_host)
            same, request = await dispatch(same_host, location=finish)
            finish_allowed = redirects.get(request) == finish and scope.allow_redirect_hop(same_host, finish)
            final, _ = await dispatch(finish)

            blocked, _ = await dispatch("https://cdn.example/unapproved")
            credentialed, _ = await dispatch("https://user:synthetic-password@cdn.example/unapproved")
            blank, _ = await dispatch("about:blank")
            subresource, _ = await dispatch("https://cdn.example/image", top_level=False)
            local_allowed = scope.note_open(loopback) is None
            local, _ = await dispatch(loopback)

        records = rows()
        logged = request_rows(records)
        expected = [
            {"kind": "tool", "phase": "request", "host": host, "reason": "fetch_web_page",
             "request_body_bytes": 0}
            for host in ("garden.example", "garden.example", "cdn.example")
        ]
        after = datetime.now(UTC)
        return {
            "redirects_fetched_and_fulfilled": (
                initial_allowed and same_allowed and finish_allowed
                and all(route.fetch.await_count == route.fulfill.await_count == 1
                        and not route.abort.await_count for route in (initial, same, final))
            ),
            "exact_private_metadata_only": [
                {key: value for key, value in row.items() if key != "ts"} for row in logged
            ] == expected,
            "timestamps": len(logged) == len(expected) and all(
                before <= datetime.strptime(row["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC) <= after
                for row in logged
            ),
            "appended_before_each_fetch": snapshots == [
                [], logged[:1], logged[:2], logged, logged, logged,
            ] and len(logged) == len(expected),
            "flag_off": off_allowed and off.fetch.await_count == off.fulfill.await_count == 1 and not off_rows,
            "loopback": local_allowed and local.fetch.await_count == local.fulfill.await_count == 1,
            "subresource": subresource.fetch.await_count == subresource.fulfill.await_count == 1,
            "about_blank": blank.continue_.await_count == 1 and not blank.fetch.await_count,
            "blocked": all(
                route.abort.await_count == 1 and route.abort.await_args.args == ("blockedbyclient",)
                and not route.fetch.await_count for route in (blocked, credentialed)
            ),
            "legacy_audit_preserved": [
                row["host"] for row in records if row.get("kind") == "browser_request"
            ] == ["garden.example", "garden.example", "garden.example", "cdn.example", "cdn.example", "127.0.0.2"],
        }
