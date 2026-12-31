"""HEA-347: overlaps() ignores 1-3 char fill values; 4+ char values keep fail-closed protection."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb_dev.eval.action_fixture import action_fixture_snapshot, probe_action_confirm, telegram_approval_proof
from hearth_nb.browser.actions import ACTION_REFUSAL, BrowserClickTool, BrowserFillTool
from hearth_nb.browser.runtime import close_browser_turn_session, set_browser_session, take_browser_session
from hearth_nb.tools.gated import ApprovalGatedTool


def _form_action(monkeypatch, fields, *, action_url="https://actions.example/apply", fill_value=None):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    snapshot = action_fixture_snapshot({
        "target": "#apply", "tag": "input", "attrs": [["type", "checkbox" if fill_value is None else "text"]],
        "form": {"action_url": action_url, "method": "POST", "fields": fields},
    }, inert_document=False)
    outcome = {}

    async def flow():
        gate = ApprovalGate(PendingApprovalStore())
        set_browser_session(SimpleNamespace(action_snapshot=AsyncMock(return_value=snapshot), close=AsyncMock()))
        try:
            tool = BrowserFillTool() if fill_value is not None else BrowserClickTool()
            kwargs = {"target": "#apply", **({"value": fill_value} if fill_value is not None else {})}
            with telegram_approval_proof("sender", (1, None)):
                outcome["result"] = await ApprovalGatedTool(tool, gate=gate, chat_id="chat").execute(**kwargs)
            pending = gate.get_pending("chat")
            outcome["prompt"] = pending.payload["confirm_prompt"] if pending else None
            if pending:
                gate.handle_user_reply("chat", "no", user_id="sender")
        finally:
            take_browser_session(("chat", "sender"))
            await close_browser_turn_session()

    asyncio.run(flow())
    return outcome


def _assert_usable_prompt(outcome, *, action_copy="will tick or untick the #apply box"):
    assert outcome["prompt"] and outcome["prompt"].startswith("I need your approval")
    assert action_copy in outcome["prompt"]
    assert "I need your approval" in outcome["result"] and not outcome["result"].is_error


@pytest.mark.parametrize("value", ["x", "on", " no ", "yes", "abc", " ab ", "a b", "\ton\n", " mit ", "mit"])
def test_short_checkbox_values_get_usable_confirm_prompt(monkeypatch, value):
    _assert_usable_prompt(_form_action(monkeypatch, [["terms", value]]))


def test_short_fill_value_gets_usable_confirm_prompt(monkeypatch):
    _assert_usable_prompt(_form_action(monkeypatch, [], fill_value="on"), action_copy="Form POST https://actions.example/")


@pytest.mark.parametrize("fields,action_url", [
    ([["q", "abcd"]], "https://actions.example/abcd"),
    ([["q", "name"]], "https://actions.example/name"),
    ([["q", "private"]], "https://actions.example/private-name"),
    ([["q", "priv"]], "https://actions.example/private-name"),
    ([["q", "  Name  "]], "https://actions.example/name"),
    ([["q", "ly b"]], "https://actions.example/apply"),
    ([["terms", "on"], ["q", "private"]], "https://actions.example/private-name"),
])
def test_four_plus_char_overlap_still_fails_closed(monkeypatch, fields, action_url):
    outcome = _form_action(monkeypatch, fields, action_url=action_url)
    assert outcome["prompt"] is None
    assert outcome["result"] == ACTION_REFUSAL and outcome["result"].is_error


@pytest.mark.parametrize("value", ["lick", " lick ", "clic"])
def test_four_char_boundary_overlap_with_summary_fails_closed(monkeypatch, value):
    # The checkbox card still describes a browser click, which overlaps "lick" and "clic".
    outcome = _form_action(monkeypatch, [["q", value]])
    assert outcome["prompt"] is None
    assert outcome["result"] == ACTION_REFUSAL and outcome["result"].is_error


def test_four_char_value_without_overlap_still_prompts(monkeypatch):
    # Fixed approval id so a random token can never contain the value.
    monkeypatch.setattr("hearth_nb.approvals_store.secrets.token_urlsafe", lambda n=24: "fixed-approval-id")
    _assert_usable_prompt(_form_action(monkeypatch, [["q", "abcd"]]))


@pytest.mark.parametrize("mode", ["short_on", "long_overlap", "delivered", "checked"])
def test_eval_probe_modes(mode):
    checks = asyncio.run(probe_action_confirm(mode))
    assert checks and all(checks.values()), checks


@pytest.mark.parametrize("mode", ["click_target_private", "click_target_redacted"])
def test_click_approval_refuses_hidden_or_changed_target(mode):
    checks = asyncio.run(probe_action_confirm(mode))
    assert checks and all(checks.values()), checks


def _fill(monkeypatch, value, label):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    snapshot = action_fixture_snapshot({
        "target": "#apply", "tag": "input", "attrs": [["name", label]],
        "form": {"action_url": "https://actions.example/apply", "method": "POST", "fields": []},
    }, inert_document=False)
    outcome = {}

    async def flow():
        gate = ApprovalGate(PendingApprovalStore())
        set_browser_session(SimpleNamespace(action_snapshot=AsyncMock(return_value=snapshot), close=AsyncMock()))
        try:
            with telegram_approval_proof("sender", (1, None)):
                outcome["result"] = await ApprovalGatedTool(BrowserFillTool(), gate=gate, chat_id="chat").execute(
                    target="#apply", value=value,
                )
            pending = gate.get_pending("chat")
            outcome["prompt"] = pending.payload["confirm_prompt"] if pending else None
            if pending:
                gate.handle_user_reply("chat", "no", user_id="sender")
        finally:
            take_browser_session(("chat", "sender"))
            await close_browser_turn_session()

    asyncio.run(flow())
    return outcome


def test_length_is_measured_on_trimmed_raw_value_before_whitespace_collapse(monkeypatch):
    # "q  z" is 4 raw chars but normalizes to the 3-char "q z"; it keeps main's label redaction.
    outcome = _fill(monkeypatch, "q  z", "q  z")
    assert outcome["prompt"] and "I need your approval" in outcome["result"]
    assert "q z" not in " ".join(outcome["prompt"].split()) and "q  z" not in outcome["prompt"]


def test_length_is_measured_before_casefold_expansion(monkeypatch):
    # "ßß" is 2 raw chars although casefold expands it to "ssss", so it is ignored like other short values.
    _assert_usable_prompt(_form_action(monkeypatch, [["terms", "ßß"]], action_url="https://actions.example/ssss"))
