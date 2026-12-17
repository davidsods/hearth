"""Current-plan redaction and browser read URL privacy."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, telegram_approval_proof
from hearth_nb.browser.action_fixture import action_fixture_snapshot
from hearth_nb.browser.actions import BrowserFillTool
from hearth_nb.browser.backend import BrowserPageState
from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session, set_browser_session
from hearth_nb.browser.tools import BrowserFindLinksTool, BrowserOpenTool, BrowserReadTool
from hearth_nb.tools.gated import ApprovalGatedTool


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
