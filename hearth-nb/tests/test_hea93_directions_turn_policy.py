"""Turn policy and stored-document routing for directions (HEA-93)."""

from pathlib import Path

import pytest

from hearth_nb.app import load_settings
from hearth_nb.document_memory import document_memory_store
from hearth_nb.document_turn import document_view_for_chat_turn
from hearth_nb.documents.prompt import followup_query_matches_stored_text
from hearth_nb.turn_policy import route_turn, user_message_requests_stub_capability

_DIRECTIONS_REQUEST = "How long to drive to Calendar Coffee?"


def test_directions_with_calendar_cue_bypass_stub_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEARTH_NB_DIRECTIONS_ENABLED", raising=False)
    assert user_message_requests_stub_capability(_DIRECTIONS_REQUEST)

    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    assert not user_message_requests_stub_capability(_DIRECTIONS_REQUEST)


def test_directions_keep_travel_time_tool_with_matching_stored_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    settings = load_settings()
    chat_id = "chat-directions"
    body = "The team plans to drive to Yosemite."
    document_memory_store(settings.data_dir).upsert_thread_document(
        chat_id,
        file_key="outing",
        filename="outing.txt",
        kind="text",
        segments=[body],
        chars_total=len(body),
        pages_total=1,
    )
    assert followup_query_matches_stored_text("How long to drive to Yosemite?", (body,))

    view, route = document_view_for_chat_turn(
        "How long to drive to Yosemite?",
        settings=settings,
        chat_id=chat_id,
        turn_route=route_turn("How long to drive to Yosemite?"),
    )

    assert view is None
    assert route.tool_allowlist == frozenset({"travel_time"})


def test_quoted_travel_wording_does_not_bypass_mail_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    text = "Search my email for the subject 'How long to drive to Yosemite?'"
    assert user_message_requests_stub_capability(text)


def test_explicit_document_question_is_not_non_document_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.documents.prompt import user_message_requests_non_document_action

    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    text = "How long does it take to drive to Yosemite according to the attached document?"
    assert not user_message_requests_non_document_action(text)
    assert user_message_requests_non_document_action("How long to drive to Yosemite?")


def test_reminder_substring_destination_does_not_force_stub_when_travel_time_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.action_verify import ToolResultRecord
    from hearth_nb.stub_capability_reply import finalize_stub_capability_turn_reply

    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    user_text = "how long to drive to Reminders Row?"
    travel_reply = "About 12 minutes to Reminders Row (local). Open in Maps: https://maps.apple.com/"
    records = [ToolResultRecord("travel_time", travel_reply, "success")]
    assert not user_message_requests_stub_capability(user_text)
    assert (
        finalize_stub_capability_turn_reply(user_text, travel_reply, tool_results=records)
        == travel_reply
    )


def test_pure_reminder_request_stays_stub_with_directions_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    assert user_message_requests_stub_capability("Remind me to buy milk at 5pm")
