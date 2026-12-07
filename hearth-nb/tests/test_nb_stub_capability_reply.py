"""HEA-114/HEA-117: stub capability sentences and exact-echo safety in hearth-nb."""

from __future__ import annotations

import pytest

from hearth_nb.action_verify import (
    MSG_STUB_CALENDAR,
    MSG_STUB_EMAIL,
    MSG_STUB_REMINDER,
    stub_capability_template,
    verify_claimed_actions,
)
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.stub_capability_reply import finalize_stub_capability_turn_reply

# Byte-for-byte copies of hearth_daemon.stub_capability_reply.unavailable_reply_for returns.
_DAEMON_UNAVAILABLE_REMINDER = (
    "I can't set reminders yet — Reminders aren't wired up. "
    "I can remember things you tell me to save as preferences."
)
_DAEMON_UNAVAILABLE_EMAIL = (
    "I can't send or search email yet — Mail isn't available in this beta. "
    "I can search files on your Mac or look things up on the web."
)


def test_stub_reminder_sentence_matches_old_engine_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    assert MSG_STUB_REMINDER == _DAEMON_UNAVAILABLE_REMINDER
    assert stub_capability_template("Remind me at 5") == _DAEMON_UNAVAILABLE_REMINDER


def test_stub_email_sentence_matches_old_engine_verbatim() -> None:
    assert MSG_STUB_EMAIL == _DAEMON_UNAVAILABLE_EMAIL
    assert stub_capability_template("Email Sam about dinner") == _DAEMON_UNAVAILABLE_EMAIL


@pytest.mark.parametrize(
    ("user_text", "echo"),
    [
        ("Reply with exactly: hearth-roundtrip-ack", "hearth-roundtrip-ack"),
        ("Reply with exactly: OK", "OK"),
        ("respond with: hearth-hea117-echo", "hearth-hea117-echo"),
        ("Say exactly: hearth-say-token", "hearth-say-token"),
    ],
)
def test_in_chat_reply_instruction_is_not_stubbed(user_text: str, echo: str) -> None:
    assert stub_capability_template(user_text) is None
    assert finalize_stub_capability_turn_reply(user_text, echo) == echo
    out = finalize_turn_reply(user_text, echo, tool_results=[])
    assert out == echo
    assert "aren't wired up" not in out.lower()
    assert "mail isn't available" not in out.lower()


def test_reply_with_exactly_send_message_token_is_echo_not_outbound() -> None:
    """Payload words must not trip outbound stub detection (HEA-117)."""
    user_text = "Reply with exactly: send a message"
    echo = "send a message"
    assert stub_capability_template(user_text) is None
    out = verify_claimed_actions(user_text, echo, tool_results=[])
    assert out == echo


def test_stub_skipped_when_send_email_tool_ran_for_approval() -> None:
    """HEA-162: approval-pending send must not be replaced by the stub sentence."""
    from hearth_nb.action_verify import ToolResultRecord, verify_claimed_actions

    user_text = "Send an email to sam@example.com with subject Hi and body There"
    records = [
        ToolResultRecord(
            "send_email",
            "APPROVAL_REQUIRED — do not claim the action completed. Tell the user: Reply yes",
            "approval_required",
        )
    ]
    assert stub_capability_template(user_text, tool_results=records) is None
    out = finalize_turn_reply(
        user_text,
        "Done — I sent the email.",
        tool_results=records,
    )
    assert "aren't wired up" not in out.lower()
    assert "mail isn't available" not in out.lower()
    assert out.startswith("Reply")
    assert verify_claimed_actions(user_text, out, tool_results=records) == out


def test_stub_reminder_replaces_false_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    reply = finalize_stub_capability_turn_reply(
        "Remind me at 5",
        "TOOL_ERROR: research_web_page is only for explicit web lookup requests.",
    )
    assert reply == MSG_STUB_REMINDER
    assert reply == _DAEMON_UNAVAILABLE_REMINDER


def test_stub_email_replaces_fixture_token() -> None:
    reply = finalize_stub_capability_turn_reply(
        "Email Sam about dinner",
        "hearth-e2e-ok3",
    )
    assert reply == MSG_STUB_EMAIL
    assert reply == _DAEMON_UNAVAILABLE_EMAIL


def test_exact_reply_preserves_case_and_hyphens_over_model_drift() -> None:
    """HEA-167: llama3.2 sometimes title-cases or drops hyphens on echo tokens."""
    user_text = "Reply with exactly: hearth-hea117-echo"
    wrong = "Hearth-hea117-echo"
    out = finalize_turn_reply(user_text, wrong, tool_results=[])
    assert out == "hearth-hea117-echo"

    ack_user = "Reply with exactly: hearth-roundtrip-ack"
    out_ack = finalize_turn_reply(ack_user, "heartroundtripack", tool_results=[])
    assert out_ack == "hearth-roundtrip-ack"


def test_stub_reminder_not_rewritten_by_delete_claim_checker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delete verify runs after stub forcing; stub sentences must not become MSG_DELETE."""
    from hearth_nb.action_verify import MSG_DELETE, verify_claimed_actions

    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    leaky = "I cancelled that — reminders are not wired up yet."
    out = verify_claimed_actions("Remind me at 5", leaky, tool_results=[])
    assert out == MSG_STUB_REMINDER
    assert out != MSG_DELETE
    assert verify_claimed_actions("Remind me at 5", MSG_STUB_REMINDER, tool_results=[]) == MSG_STUB_REMINDER


def test_stub_calendar_replaces_hybrid_fake_success() -> None:
    hybrid = (
        "I can't access your calendar directly. "
        "Here is what is on your calendar: Team standup at 9am."
    )
    reply = finalize_stub_capability_turn_reply(
        "What is on my calendar tomorrow?",
        hybrid,
    )
    assert reply == MSG_STUB_CALENDAR
    assert "Calendar integration isn't wired up" in reply
    assert "on your calendar:" not in reply.lower()