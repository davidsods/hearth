"""Current-plan redaction and browser read URL privacy."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb_dev.eval.action_fixture import action_fixture_snapshot, telegram_approval_proof
from hearth_nb.browser.actions import ACTION_REFUSAL, BrowserClickTool, BrowserFillTool
from hearth_nb.browser.backend import BrowserPageState
from hearth_nb.browser.runtime import (
    begin_browser_turn, browser_host_scope, close_browser_turn_session, set_browser_session, take_browser_session,
)
from hearth_nb.browser.tools import BrowserFindLinksTool, BrowserOpenTool, BrowserReadTool
from hearth_nb.tools.gated import ApprovalGatedTool

@pytest.fixture(autouse=True)
def _read_only_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the read-only browser; HEA-416 turned the rest on by default."""
    for name in ("ACTIONS", "QWEN_ENTRY", "SITE_LINKS"):
        monkeypatch.setenv(f"HEARTH_NB_BROWSER_{name}_ENABLED", "0")



def test_john_smith_fill_has_usable_redacted_prompt(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")

    async def flow():
        chat, sender = "name-chat", "name-sender"
        gate = ApprovalGate(PendingApprovalStore())
        snapshot = action_fixture_snapshot({
            "target": "#name", "tag": "input", "attrs": [["name", "Full name"]], "label": "Name on site",
            "form": {"action_url": "https://actions.example/on-site", "method": "POST"},
        }, inert_document=False)
        set_browser_session(SimpleNamespace(action_snapshot=AsyncMock(return_value=snapshot), close=AsyncMock()))
        with telegram_approval_proof(sender, (1, None)):
            result = await ApprovalGatedTool(BrowserFillTool(), gate=gate, chat_id=chat).execute(
                target="#name", value="John Smith",
            )
        prompt = gate.get_pending(chat).payload["confirm_prompt"]
        assert prompt.startswith("I need your approval")
        assert "Full name: <10 characters>" in prompt
        assert "John Smith" not in prompt and "John Smith" not in result
        await close_browser_turn_session()
        gate.handle_user_reply(chat, "no", user_id=sender)
        from hearth_nb.browser.runtime import take_browser_session

        assert take_browser_session((chat, sender)) is not None

    asyncio.run(flow())


def test_browser_read_results_strip_query_and_fragment_in_urls(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    url = "https://actions.example/on-site?q=John+Smith#John-Smith"
    link = "https://actions.example/next?name=John%20Smith#John-Smith"

    async def flow():
        begin_browser_turn(f"Open {url}")
        state = BrowserPageState(url, text=f"Read about it at {url}", links=((link, "Next"),))
        session = SimpleNamespace(page=state, open_url=AsyncMock(return_value=state), close=AsyncMock())
        set_browser_session(session)
        try:
            results = [await BrowserOpenTool().execute(url), await BrowserReadTool().execute(),
                       await BrowserFindLinksTool().execute()]
            for result in results:
                assert "https://actions.example/on-site" in result
                assert "John" not in result and "Smith" not in result
            assert "https://actions.example/next" in results[-1]
        finally:
            await close_browser_turn_session()

    asyncio.run(flow())


@pytest.mark.parametrize(("action_path", "label", "shown"), [
    ("return", "  Email   updates  ", "Email updates"),
    ("return", "private-name", "#form"),
    ("private-name", "Email updates", None),
])
def test_checkbox_card_sanitizes_label_and_refuses_unsafe_destination(action_path, label, shown, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    value = "private-name"
    url = f"https://actions.example/{action_path}"
    snapshot = action_fixture_snapshot({
        "target": "#form", "tag": "input", "attrs": [["type", "checkbox"]], "label": label, "form": {
            "action_url": f"{url}?search={value}#review", "method": "POST", "fields": [["query", value]],
        },
    }, inert_document=False)

    async def flow():
        gate = ApprovalGate(PendingApprovalStore())
        session = SimpleNamespace(
            action_snapshot=AsyncMock(return_value=snapshot), perform_action=AsyncMock(), close=AsyncMock(),
        )
        set_browser_session(session)
        try:
            with telegram_approval_proof("sender", (1, None)):
                result = await ApprovalGatedTool(BrowserClickTool(), gate=gate, chat_id="chat").execute(target="#form")
            pending = gate.get_pending("chat")
            session.perform_action.assert_not_awaited()
            if shown:
                prompt = pending.payload["confirm_prompt"]
                decline = gate.handle_user_reply("chat", "no", user_id="sender")
                assert "Cancelled" in decline and gate.get_pending("chat") is None
                session.perform_action.assert_not_awaited()
                assert prompt in result
                assert f"will tick or untick the {shown} box" in prompt
                assert "Form POST" not in prompt
                assert value not in result and "#review" not in result
            else:
                assert result == ACTION_REFUSAL and result.is_error
                assert pending is None
        finally:
            take_browser_session(("chat", "sender"))
            await close_browser_turn_session()

    asyncio.run(flow())


@pytest.mark.parametrize("with_destination", [True, False])
def test_link_handoff_hides_private_url_components(monkeypatch, with_destination):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    destination = "https://actions.example/account"
    snapshot = action_fixture_snapshot({
        "target": "#open", "tag": "a", "navigation_url": f"{destination}?value=private#review" if with_destination else None,
    }, inert_document=False)

    async def flow():
        gate = ApprovalGate(PendingApprovalStore())
        set_browser_session(SimpleNamespace(action_snapshot=AsyncMock(return_value=snapshot), close=AsyncMock()))
        try:
            with telegram_approval_proof("sender", (1, None)):
                result = await ApprovalGatedTool(BrowserClickTool(), gate=gate, chat_id="chat").execute(target="#open")
            assert gate.get_pending("chat") is None
            if with_destination:
                assert "activate the link yourself" in result
                assert "private" not in result and "#review" not in result
            else:
                assert result == ACTION_REFUSAL
        finally:
            take_browser_session(("chat", "sender"))
            await close_browser_turn_session()

    asyncio.run(flow())


def test_model_results_scrub_relative_urls_in_text_and_links(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    url = "https://actions.example/form"
    state = BrowserPageState(
        url, text=("Read /return?q=John+Smith#review and //actions.example/p?q=private#topic or docs/return?q=private. "
                   "Also see ?q=private, return?private, return#private, #private, ../return?private, "
                   "./return#private and mailto:demo@example.test?private. Ready? Choose a path / finish."),
        links=(("/return?q=John+Smith#review", "//actions.example/p?q=private#topic"),
               ("//actions.example/p?q=private#topic", "View /return?q=John+Smith#review"),
               ("?q=private", "Query ?q=private"), ("return?private", "Bare return#private"),
               ("#private", "Fragment #private")),
    )

    async def flow():
        begin_browser_turn(f"Open {url}")
        set_browser_session(SimpleNamespace(page=state, open_url=AsyncMock(return_value=state), close=AsyncMock()))
        try:
            for result in (await BrowserOpenTool().execute(url), await BrowserReadTool().execute(),
                           await BrowserFindLinksTool().execute()):
                assert "/return" in result and "//actions.example/p" in result
                for secret in ("John", "Smith", "private", "#review", "#topic", "?q="):
                    assert secret not in result
            assert "Ready? Choose a path / finish." in await BrowserReadTool().execute()
        finally:
            await close_browser_turn_session()

    asyncio.run(flow())


def test_read_preview_counts_visible_text_with_redacted_url(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    url = "https://actions.example/form?value=private#review"
    state = BrowserPageState(url, text="Visible form content. " * 300 + "See /return?q=private#review")

    async def flow():
        observations = []
        begin_browser_turn(f"Open {url}", page_observations=observations)
        browser_host_scope().tool_result_bucket = tmp_path
        set_browser_session(SimpleNamespace(page=state, open_url=AsyncMock(return_value=state), close=AsyncMock()))
        try:
            result = await BrowserOpenTool().execute(url)
            assert result.startswith("Opened https://actions.example/form\n") and len(result) > 4000
            assert "private" not in result and "#review" not in result
            observation = observations[-1]
            assert observation.outcome == "text"
            assert 0 < observation.text_chars < 4000
        finally:
            await close_browser_turn_session()

    asyncio.run(flow())
