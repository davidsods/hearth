"""HEA-425: a blocked page gets a reply that names what went wrong, never invented content."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb.action_verify import MSG_WEB, classify_tool_result
from hearth_nb.browser.backend import PlaywrightBrowserBackend, _navigation_timeout
from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope, set_browser_session
from hearth_nb.browser.tools import BrowserOpenTool
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.web_search_runtime import is_page_fetch_failure_tool_message

URL = "https://library.example/catalog"
PROMPT = f"Summarize {URL}"
INVENTED = "Done! The fictional catalog lists nine books."
CLOUD_CHECK = "Just a moment... Checking your browser before accessing library.example."


def _backend(monkeypatch, *, status=200, html="", text="fictional catalog", redirect="", timeouts=0):
    backend = PlaywrightBrowserBackend()
    backend._context = object()
    backend._page = SimpleNamespace(
        url=URL, main_frame=object(), content=AsyncMock(return_value=html or f"<p>{text}</p>"),
        inner_text=AsyncMock(return_value=text), title=AsyncMock(return_value=""),
    )
    monkeypatch.setattr(backend, "_ensure_primary_page", AsyncMock(return_value=None))
    monkeypatch.setattr(backend, "_blank_page", AsyncMock())
    monkeypatch.setattr(backend, "_capture_links", AsyncMock(return_value=()))
    seen = []

    async def goto(url, **kwargs):
        # The route guard grants each request once, so a retry needs its own grant.
        assert browser_host_scope().allow_top_level_request(url)
        seen.append(url)
        if len(seen) <= timeouts:
            raise TimeoutError("fictional diagnostic")
        request = Mock(url=url, redirected_from=None)
        if redirect and url == URL:
            backend._pending_redirects[request] = redirect
        return SimpleNamespace(status=status, request=request)

    backend._page.goto = goto
    return backend, seen


def _open(monkeypatch, backend, *, actions=False):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", str(int(actions)))

    async def run():
        begin_browser_turn(PROMPT)
        set_browser_session(backend)
        return str(await BrowserOpenTool().execute(URL)), browser_host_scope()

    return asyncio.run(run())


def _reply(result, scope, model_reply=INVENTED):
    record = classify_tool_result("browser_open", result, source="browser_prefetch", outcome="failed", research_url=URL)
    return finalize_turn_reply(
        PROMPT, model_reply, tool_results=[record], page_observations=scope.page_observations,
    )


BLOCKED = [
    ({"status": 403}, "HTTP 403"),
    ({"status": 404}, "HTTP 404"),
    ({"status": 410}, "HTTP 410"),
    ({"status": 429}, "HTTP 429"),
    ({"status": 500}, "HTTP 500"),
    ({"status": 503}, "HTTP 503"),
    ({"status": 401}, "sign-in"),
    ({"timeouts": 2}, "didn't finish loading"),
    ({"redirect": "https://library.example/login?next=catalog"}, "sign-in"),
    ({"status": 403, "html": '<iframe title="CAPTCHA"></iframe>'}, "you're human"),
    ({"status": 503, "text": CLOUD_CHECK}, "you're human"),
    ({"status": 200, "text": "Verify you are human by completing the action below."}, "you're human"),
]


@pytest.mark.parametrize(("page", "reason"), BLOCKED)
def test_read_only_reply_names_the_reason(monkeypatch, page, reason):
    backend, seen = _backend(monkeypatch, **page)
    result, scope = _open(monkeypatch, backend)

    assert is_page_fetch_failure_tool_message(result) and reason in result
    assert backend.page is None and scope.page_observations[-1].outcome == "failed"
    assert len(seen) == (2 if page.get("timeouts") else 1)
    for model_reply in (INVENTED, "I couldn't load that page.", ""):
        reply = _reply(result, scope, model_reply)
        assert reason in reply and URL in reply
        assert "fictional" not in reply and "Done" not in reply
    # Delivery can finalize the same reply twice.
    assert _reply(result, scope, reply) == reply


@pytest.mark.parametrize(("page", "reason"), BLOCKED[1:6] + BLOCKED[7:8])
def test_action_turn_reply_names_the_reason(monkeypatch, page, reason):
    backend, _ = _backend(monkeypatch, **page)
    result, scope = _open(monkeypatch, backend, actions=True)
    assert f"I could not open {URL}." in result and reason in result
    assert f"I could not open {URL}." in scope.incomplete_reply() and reason in scope.incomplete_reply()
    assert "None yet" in scope.incomplete_reply()


@pytest.mark.parametrize("page", [BLOCKED[9][0], BLOCKED[10][0], BLOCKED[11][0]])
def test_action_turn_hands_a_bot_check_to_the_user(monkeypatch, page):
    backend, seen = _backend(monkeypatch, **page)
    result, scope = _open(monkeypatch, backend, actions=True)
    assert scope.handoff and "Complete the CAPTCHA on the website." in result
    assert len(seen) == 1


def test_one_timeout_recovers(monkeypatch):
    backend, seen = _backend(monkeypatch, timeouts=1)
    result, scope = _open(monkeypatch, backend)
    assert "fictional catalog" in result and len(seen) == 2
    assert not scope.page_observations[-1].failure


def test_ordinary_pages_still_open(monkeypatch):
    article = "How sites verify you are human. " + "A long article about bot checks and captcha history. " * 30
    for page in (
        {"text": article},
        {"text": "Contact us", "html": '<p>Contact us</p><div class="g-recaptcha"></div>'},
        {"redirect": "https://library.example/guides/sign-in-help"},
    ):
        backend, _ = _backend(monkeypatch, **page)
        result, scope = _open(monkeypatch, backend)
        assert result.startswith("Opened "), page
        assert not scope.page_observations[-1].failure


def test_reason_is_kept_only_for_a_failed_page(monkeypatch):
    backend, _ = _backend(monkeypatch, status=404)
    result, scope = _open(monkeypatch, backend)
    record = classify_tool_result("browser_open", result, source="browser_prefetch", outcome="failed", research_url=URL)
    unknown = [type(obs)(obs.tool, obs.requested_url, None, "failed") for obs in scope.page_observations]
    for observations in (unknown, scope.page_observations + unknown):
        reply = finalize_turn_reply(PROMPT, INVENTED, tool_results=[record], page_observations=observations)
        assert "HTTP 404" not in reply and "fictional" not in reply
    assert MSG_WEB not in _reply(result, scope)


def test_playwright_timeout_type_only(monkeypatch):
    class FakeTimeout(Exception):
        pass

    monkeypatch.setitem(sys.modules, "playwright.async_api", SimpleNamespace(TimeoutError=FakeTimeout))
    assert _navigation_timeout(FakeTimeout())
    assert not _navigation_timeout(RuntimeError("timeout"))
