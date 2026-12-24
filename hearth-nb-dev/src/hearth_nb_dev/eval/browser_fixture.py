"""Hermetic browser fixtures for shared eval cases (HEA-227)."""

from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from hearth_nb.browser.backend import (
    BrowserPageState,
    FakeBrowserBackend,
    reset_browser_backend_for_tests,
    set_browser_backend_for_tests,
)
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.web_search_runtime import page_fetch_failed_tool_message

_LOCAL: _LocalHttpFixture | None = None


class _TransientFailureBrowserFixture(FakeBrowserBackend):
    def __init__(self, fixtures: dict[str, str], fail_once: list[str]) -> None:
        super().__init__(fixtures=fixtures)
        self._fail_once = set(fail_once)

    async def open_url(self, url: str, *, tool: str, scope: BrowserHostScope) -> BrowserPageState | str:
        if url in self._fail_once:
            self._fail_once.remove(url)
            return page_fetch_failed_tool_message(url)
        return await super().open_url(url, tool=tool, scope=scope)


class _LocalHttpFixture:
    def __init__(self, base_url: str, httpd: ThreadingHTTPServer) -> None:
        self.base_url = base_url.rstrip("/")
        self._httpd = httpd

    def shutdown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _start_local_server(pages: Mapping[str, str]) -> _LocalHttpFixture:
    bodies = {str(path).lstrip("/"): str(html) for path, html in pages.items()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            del format, args

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].lstrip("/")
            body = bodies.get(path, "").encode("utf-8")
            code = 200 if path in bodies else 404
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            self.send_response(403)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    return _LocalHttpFixture(f"http://127.0.0.1:{port}", httpd)


def apply_browser_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    global _LOCAL
    if not meta:
        return False
    fake_pages = meta.get("browser_fake_pages")
    if isinstance(fake_pages, dict) and fake_pages:
        # HEA-285: multi-host https pages served by FakeBrowserBackend (no network).
        fixtures = {str(k): str(v) for k, v in fake_pages.items()}
        if meta.get("browser_fake_route_iframes"):
            from hearth_nb_dev.eval.browser_route_fixture import BrowserRouteFixture

            set_browser_backend_for_tests(BrowserRouteFixture(fixtures))
        elif fail_once := meta.get("browser_fake_fail_once"):
            set_browser_backend_for_tests(_TransientFailureBrowserFixture(fixtures, fail_once))
        else:
            set_browser_backend_for_tests(FakeBrowserBackend(fixtures=fixtures))
        return True
    pages = meta.get("browser_eval_pages")
    if isinstance(pages, dict) and pages:
        _LOCAL = _start_local_server(pages)
        os.environ["HEARTH_BROWSER_EVAL_BASE_URL"] = _LOCAL.base_url
        return True
    url = meta.get("web_fixture_url")
    html = meta.get("web_fixture_html")
    if url and html is not None:
        set_browser_backend_for_tests(FakeBrowserBackend(fixtures={str(url): str(html)}))
        return True
    return False


def clear_browser_eval_fixture() -> None:
    global _LOCAL
    reset_browser_backend_for_tests()
    if _LOCAL is not None:
        _LOCAL.shutdown()
        _LOCAL = None
    os.environ.pop("HEARTH_BROWSER_EVAL_BASE_URL", None)


def browser_eval_prompt_base_url() -> str:
    if _LOCAL is not None:
        return _LOCAL.base_url
    return (os.environ.get("HEARTH_BROWSER_EVAL_BASE_URL") or "").strip()
