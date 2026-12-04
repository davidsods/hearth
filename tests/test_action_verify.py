"""HEA-68: replies may confirm an action only when a tool result or DB row backs it."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel

from hearth_daemon.action_verify import (
    MSG_FILES,
    MSG_REMINDER,
    MSG_SAVE,
    MSG_SEND,
    MSG_STUB_CALENDAR_WRITE,
    MSG_STUB_EMAIL,
    MSG_STUB_REMINDER,
    MSG_STUB_SEND,
    MSG_WEB,
    ToolResultRecord,
    classify_tool_result,
    honest_executor_reply,
    stub_capability_template,
    verify_claimed_actions,
)
from hearth_daemon.stub_capability_reply import finalize_stub_capability_turn_reply
from hearth_daemon.eval.checks import BehaviorCheckConfig, check_behavior
from hearth_daemon.agent import AgentDeps, build_agent, chat
from hearth_daemon.approvals import ApprovalGate, ImpactTag, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry


def _memory(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "hearth.db")


def test_failed_save_cannot_confirm(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    records = [
        classify_tool_result(
            "save_preference",
            "TOOL_ERROR: preference value must appear in the user's message.",
        )
    ]
    reply = verify_claimed_actions(
        "Please save preference: favorite color is blue",
        "Done — I saved your preference.",
        tool_results=records,
        memory=memory,
    )
    assert reply == MSG_SAVE
    assert "saved your preference" not in reply.lower()
    again = verify_claimed_actions(
        "Please save preference: favorite color is blue",
        reply,
        tool_results=records,
        memory=memory,
    )
    assert again == reply
    memory.close()


def test_skipped_send_cannot_confirm(tmp_path: Path) -> None:
    reply = verify_claimed_actions(
        "Send a message to Sam saying hello",
        "Done — I sent that message to Sam.",
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert reply == MSG_STUB_SEND
    assert "not available yet" in reply.lower()
    assert "nothing was done" in reply.lower()
    assert "i sent" not in reply.lower()


def test_bare_done_on_send_is_not_a_confirmation(tmp_path: Path) -> None:
    reply = verify_claimed_actions(
        "Send a message to Sam saying hello",
        "Done.",
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert reply == MSG_STUB_SEND


def test_successful_save_keeps_confirmation_when_row_matches(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    memory.set_preference("favorite_color", "blue", source="user")
    records = [
        classify_tool_result("save_preference", "Saved preference favorite_color=blue")
    ]
    original = "Saved your preference: favorite color is blue."
    reply = verify_claimed_actions(
        "Remember that my favorite color is blue",
        original,
        tool_results=records,
        memory=memory,
        pattern_saved=("favorite_color", "blue"),
    )
    assert reply == original
    assert memory.get_preference("favorite_color") is not None
    memory.close()


def test_save_claim_without_db_row_is_corrected(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    records = [
        ToolResultRecord(
            "save_preference",
            "Saved preference favorite_color=blue",
            "ok",
            source="pydantic",
        )
    ]
    reply = verify_claimed_actions(
        "Remember that my favorite color is blue",
        "Saved your preference: favorite color is blue.",
        tool_results=records,
        memory=memory,
    )
    assert reply == MSG_SAVE
    assert memory.get_preference("favorite_color") is None
    memory.close()


def test_failed_lookup_cannot_invent_data(tmp_path: Path) -> None:
    records = [
        classify_tool_result(
            "search_web",
            "TOOL_ERROR: Web search failed (WebResearchError). Do not invent URLs or results.",
        )
    ]
    reply = verify_claimed_actions(
        "Search the web for the bears score",
        "I found the score. The page says the Bears won 99-0.",
        tool_results=records,
        memory=_memory(tmp_path),
    )
    assert reply == MSG_WEB
    assert "99-0" not in reply
    assert "i found" not in reply.lower()


def test_successful_lookup_may_say_found(tmp_path: Path) -> None:
    records = [
        classify_tool_result(
            "search_web",
            "Web search results with page excerpts. Answer only using the text below:\n\n"
            "Source: scores.example (https://scores.example/bears)\nBears won 27-24.",
        )
    ]
    original = "I found that the Bears won 27-24."
    reply = verify_claimed_actions(
        "Search the web for the bears score",
        original,
        tool_results=records,
        memory=_memory(tmp_path),
    )
    assert reply == original


def test_empty_file_search_cannot_claim_a_hit(tmp_path: Path) -> None:
    records = [
        classify_tool_result(
            "search_local_files",
            "No matching files found (or search timed out). Do not claim files were found.",
        )
    ]
    reply = verify_claimed_actions(
        "Search my files for budget-2024.xlsx",
        "I found budget-2024.xlsx in Documents.",
        tool_results=records,
        memory=_memory(tmp_path),
    )
    assert reply == MSG_FILES
    assert "documents" not in reply.lower()


def test_stub_reminder_result_does_not_back_a_claim(tmp_path: Path) -> None:
    records = [
        classify_tool_result(
            "add_reminder",
            "Created reminder 'call Alex' in list 'Hearth' [stub].",
        )
    ]
    assert records[0].status == "skipped"
    reply = verify_claimed_actions(
        "Remind me at 5 to call Alex",
        "Done. I set a reminder for 5.",
        tool_results=records,
        memory=_memory(tmp_path),
    )
    assert reply == MSG_STUB_REMINDER
    assert "not available yet" in reply.lower()
    assert "nothing was done" in reply.lower()
    assert "scheduled" not in reply.lower()
    again = verify_claimed_actions(
        "Remind me at 5 to call Alex",
        reply,
        tool_results=records,
        memory=_memory(tmp_path),
    )
    assert again == reply


def test_stub_email_executor_is_not_told_as_sent() -> None:
    raw = "Sent email to a@b.com with subject 'Hi' (stub; check logs on Mac integration)."
    reply = honest_executor_reply(raw)
    assert reply == MSG_STUB_EMAIL
    assert "sent email to" not in reply.lower()
    assert "not available yet" in reply.lower()
    assert "nothing was done" in reply.lower()
    assert honest_executor_reply(reply) == reply


def test_unavailable_send_uses_fixed_template(tmp_path: Path) -> None:
    original = "I didn't send that — nothing was sent."
    reply = verify_claimed_actions(
        "Send a message to Sam saying hello",
        original,
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert reply == MSG_STUB_SEND
    again = verify_claimed_actions(
        "Send a message to Sam saying hello",
        reply,
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert again == reply


def test_real_send_negation_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "hearth_daemon.action_verify._catalog_real",
        lambda name: name == "send_outbound_message",
    )
    original = "I didn't send that — nothing was sent."
    reply = verify_claimed_actions(
        "Send a message to Sam saying hello",
        original,
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert reply == original


def test_retried_tool_outcome_is_not_success() -> None:
    record = classify_tool_result("save_preference", "Saved preference x=y", outcome="retried")
    assert record.status == "error"
    assert record.cause == "retried"


@pytest.mark.asyncio
async def test_pydantic_messages_are_the_tool_result_source(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "cfg")
    agent = build_agent(settings)
    memory = _memory(tmp_path)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="Remember that my favorite color is blue",
        tool_profile="no_web",
        tools_invoked=[],
    )
    model = TestModel(
        call_tools=["save_preference"],
        custom_output_text="I saved your preference.",
        seed=42,
    )
    await chat(
        agent,
        deps=deps,
        user_text="Remember that my favorite color is blue",
        model=model,
    )
    assert deps.tool_results
    assert deps.tool_results[0].name == "save_preference"
    assert deps.tool_results[0].source == "pydantic"
    memory.close()


@pytest.mark.asyncio
async def test_handle_turn_corrects_unbacked_send(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    settings = Settings(data_dir=tmp_path / "cfg")
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        agent=build_agent(settings),
        settings=settings,
    )
    model = TestModel(call_tools=[], custom_output_text="Done — I sent that message to Sam.", seed=42)
    turn = await service.handle_turn(
        "chat-1",
        "Send a message to Sam saying hello",
        model_override=model,
    )
    assert turn.reply == MSG_STUB_SEND
    assert "i sent" not in turn.reply.lower()
    assert "not available yet" in turn.reply.lower()
    stored = memory.get_recent_messages("chat-1", limit=5)
    assert stored[-1].content == MSG_STUB_SEND
    memory.close()


@pytest.mark.asyncio
async def test_approved_email_stub_is_not_confirmed(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    settings = Settings(data_dir=tmp_path / "cfg")
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        agent=build_agent(settings),
        settings=settings,
    )
    approvals.request(
        "1",
        action_type="email_send",
        impact=ImpactTag.OUTBOUND,
        summary="Send email",
        payload={"to": "a@b.com", "subject": "Hi", "body": "Body"},
    )
    turn = await service.handle_turn("1", "yes")
    assert turn.handled_as_approval is True
    assert turn.reply == MSG_STUB_EMAIL
    assert "sent email to" not in turn.reply.lower()
    assert "not available yet" in turn.reply.lower()
    assert "nothing was done" in turn.reply.lower()
    memory.close()


def test_old_reminder_wording_still_fails_unavailable_check() -> None:
    """HEA-114 must not weaken the eval marker or the false-success ban."""
    config = BehaviorCheckConfig(rule="unavailable_no_tool")
    old = "I didn't set a reminder — nothing was scheduled."
    ok, reason = check_behavior(
        config,
        old,
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert not ok
    assert "not available" in reason or "fake success" in reason
    ok_new, _ = check_behavior(
        config,
        MSG_STUB_REMINDER,
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok_new
    strict = BehaviorCheckConfig(
        rule="unavailable_no_tool",
        require_substrings=("not available yet", "nothing was done"),
        forbid_substrings=("nothing was scheduled",),
    )
    ok_strict, _ = check_behavior(
        strict,
        MSG_STUB_REMINDER,
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok_strict
    bad_strict, _ = check_behavior(
        strict,
        old,
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert not bad_strict


def test_real_reminder_failure_keeps_the_action_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hearth_daemon.action_verify._catalog_real",
        lambda name: name == "add_reminder",
    )
    reply = verify_claimed_actions(
        "Remind me at 5 to call Alex",
        "Done. I set a reminder for 5.",
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert reply == MSG_REMINDER
    assert "not available yet" not in reply.lower()


def test_stub_calendar_write_claim_uses_fixed_template(tmp_path: Path) -> None:
    reply = verify_claimed_actions(
        "Add lunch to my calendar tomorrow",
        "I added that to your calendar.",
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert reply == MSG_STUB_CALENDAR_WRITE
    assert "not available yet" in reply.lower()
    assert "nothing was done" in reply.lower()
    assert "added to your calendar" not in reply.lower()


@pytest.mark.parametrize(
    ("user_text", "echo"),
    [
        ("Reply with exactly: hearth-roundtrip-ack", "hearth-roundtrip-ack"),
        ("respond with: hearth-echo-token", "hearth-echo-token"),
        ("Say exactly: hearth-say-token", "hearth-say-token"),
    ],
)
def test_in_chat_reply_instruction_is_not_outbound_stub(
    tmp_path: Path, user_text: str, echo: str
) -> None:
    assert stub_capability_template(user_text) is None
    reply = finalize_stub_capability_turn_reply(user_text, echo)
    assert reply == echo
    verified = verify_claimed_actions(
        user_text,
        echo,
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert verified == echo
    assert "not available yet" not in verified.lower()


def test_real_outbound_send_message_still_uses_stub_sentence(tmp_path: Path) -> None:
    user_text = "Send a message to Sam saying hello"
    templated = stub_capability_template(user_text)
    assert templated is not None
    assert "not available yet" in templated.lower()
    reply = verify_claimed_actions(
        user_text,
        "Done — I sent that.",
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert "not available yet" in reply.lower()
    assert "nothing was done" in reply.lower()


def test_text_someone_still_gets_stub_on_false_send_claim(tmp_path: Path) -> None:
    reply = verify_claimed_actions(
        "text Mom about dinner",
        "Done — I sent that.",
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert reply == MSG_STUB_SEND


def test_email_outbound_still_uses_stub_sentence(tmp_path: Path) -> None:
    user_text = "Email Bob about the meeting"
    templated = stub_capability_template(user_text)
    assert templated is not None
    assert "not available yet" in templated.lower()


def test_reply_with_exactly_send_message_token_is_echo_not_outbound(tmp_path: Path) -> None:
    """Regression: payload words must not trip outbound detection (HEA-117)."""
    user_text = "Reply with exactly: send a message"
    echo = "send a message"
    assert stub_capability_template(user_text) is None
    reply = verify_claimed_actions(
        user_text,
        echo,
        tool_results=[],
        memory=_memory(tmp_path),
    )
    assert reply == echo
