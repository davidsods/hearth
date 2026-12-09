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
    body = "The team plans to drive to Calendar Coffee."
    document_memory_store(settings.data_dir).upsert_thread_document(
        chat_id,
        file_key="outing",
        filename="outing.txt",
        kind="text",
        segments=[body],
        chars_total=len(body),
        pages_total=1,
    )
    assert followup_query_matches_stored_text(_DIRECTIONS_REQUEST, (body,))

    view, route = document_view_for_chat_turn(
        _DIRECTIONS_REQUEST,
        settings=settings,
        chat_id=chat_id,
        turn_route=route_turn(_DIRECTIONS_REQUEST),
    )

    assert view is None
    assert route.tool_allowlist == frozenset({"travel_time"})
