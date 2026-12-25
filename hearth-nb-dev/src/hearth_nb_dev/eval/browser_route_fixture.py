"""Replay fixture iframe navigations through the Playwright route handler without I/O."""

from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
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
