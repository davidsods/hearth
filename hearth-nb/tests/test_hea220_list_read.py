"""HEA-220 named-list reads are deterministic and corrected when model-backed."""

from __future__ import annotations

import asyncio

import pytest

from hearth_nb.action_verify import MSG_STUB_LISTS
from hearth_nb.app import chat
from hearth_nb.lists.runtime import get_lists_store, reset_lists_store_for_tests
from test_hea220_list_false_claim_regression import (
    _StreamingOllama,
    _boot,
    _settings,
    _stream_text,
    streaming_ollama_url,
)


@pytest.fixture(autouse=True)
def _lists_reset() -> None:
    reset_lists_store_for_tests()
    yield
    reset_lists_store_for_tests()


def _seed() -> None:
    get_lists_store().add_items(chat_id="hea220", list_name="groceries", items=["milk", "eggs"])


def _chat(prompt: str, settings) -> str:
    return asyncio.run(chat(prompt, settings=settings, chat_id="hea220", source_message_id="hea220-read"))


def test_simple_read_is_deterministic_and_recorded(
    tmp_path, monkeypatch: pytest.MonkeyPatch, streaming_ollama_url: str
) -> None:
    _boot(monkeypatch, tmp_path, streaming_ollama_url, lists_enabled=True)
    monkeypatch.setenv("HEARTH_TRACING", "1")
    _seed()
    settings = _settings(tmp_path, streaming_ollama_url)
    _StreamingOllama.scripts = [_stream_text("Your groceries list is currently empty.")]

    reply = _chat("what's on my groceries list?", settings)

    assert "- milk" in reply and "- eggs" in reply
    from hearth_nb import tracing

    trace = tracing.get_tracing(settings).store.recent_turns(limit=1)[0]
    assert "read_list" in trace["tools_invoked"]


def test_broader_read_false_empty_claim_is_backstopped(
    tmp_path, monkeypatch: pytest.MonkeyPatch, streaming_ollama_url: str
) -> None:
    _boot(monkeypatch, tmp_path, streaming_ollama_url, lists_enabled=True)
    _seed()
    _StreamingOllama.scripts = [_stream_text("Your groceries list is currently empty.")]

    reply = _chat(
        "can you tell me what's on my groceries list and how many things there are",
        _settings(tmp_path, streaming_ollama_url),
    )

    assert "- milk" in reply and "- eggs" in reply


def test_genuinely_empty_read_is_honest(
    tmp_path, monkeypatch: pytest.MonkeyPatch, streaming_ollama_url: str
) -> None:
    _boot(monkeypatch, tmp_path, streaming_ollama_url, lists_enabled=True)
    reply = _chat("show me my groceries list", _settings(tmp_path, streaming_ollama_url))
    assert reply == "Your groceries list is empty."


def test_lists_off_keeps_existing_stub(
    tmp_path, monkeypatch: pytest.MonkeyPatch, streaming_ollama_url: str
) -> None:
    _boot(monkeypatch, tmp_path, streaming_ollama_url, lists_enabled=False)
    _StreamingOllama.scripts = [_stream_text("Your groceries list is currently empty.")]
    assert _chat("what's on my groceries list?", _settings(tmp_path, streaming_ollama_url)) == MSG_STUB_LISTS
