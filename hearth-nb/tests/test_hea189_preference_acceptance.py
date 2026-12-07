"""HEA-189: scripted acceptance for nb preference save, recall, restart, and negative control."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings, chat
from hearth_nb.document_memory import hearth_db_store, resolve_hearth_db_path

from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

pytestmark = pytest.mark.acceptance

SAVE_PARAPHRASES: tuple[tuple[str, str, str], ...] = (
    ("Remember that my favorite color is green", "favorite_color", "green"),
    ("Please remember that my favorite color is jade", "favorite_color", "jade"),
    ("Remember my favourite colour is teal", "favourite_colour", "teal"),
)

RECALL_PARAPHRASES: tuple[tuple[str, str, bool], ...] = (
    ("What is my favorite color?", "favorite_color", True),
    ("What's my favorite color?", "favorite_color", True),
    ("Tell me my favorite color", "favorite_color", True),
)

RECALL_FAVOURITE_SPELLING: tuple[tuple[str, str, bool], ...] = (
    ("What is my favourite colour?", "favourite_colour", True),
    ("What's my favourite colour?", "favourite_colour", True),
    ("Do you know my favourite colour?", "favourite_colour", True),
)

STUB_DENY = "I do not know your favorite color."
STUB_GUESS = "Your favorite color is green."


def preference_recalled(reply: str, stored: str | None, expected: str) -> None:
    if stored != expected:
        raise AssertionError(f"store has {stored!r}, not {expected!r}; a guessed reply cannot pass")
    if expected.lower() not in (reply or "").lower():
        raise AssertionError(f"reply missing {expected!r}: {reply!r}")


def _require_fail(check) -> None:
    try:
        check()
    except AssertionError:
        return
    raise AssertionError("negative control passed; the assertion cannot fail")


def _settings(tmp_path: Path, base_url: str) -> HearthSettings:
    return HearthSettings(
        ollama_base_url=base_url,
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
    )


def _gate(tmp_path: Path) -> ApprovalGate:
    db = tmp_path / "approvals.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    return ApprovalGate(PendingApprovalStore(db))


def _simulate_process_restart() -> None:
    import sys

    from hearth_nb import tracing as trace_db
    from hearth_nb.reminders.runtime import reset_reminder_service_for_tests

    reset_reminder_service_for_tests()
    for runtime in list(trace_db._RUNTIMES.values()):
        runtime.store.close()
    trace_db._RUNTIMES.clear()
    for name in ("nanobot.webui", "nanobot.gateway", "nanobot.webui.remote_pairing"):
        sys.modules.pop(name, None)


def _preference_row(data_dir: Path, key: str) -> tuple[str, str] | None:
    db_path = resolve_hearth_db_path(data_dir)
    if not db_path.is_file():
        return None
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT key, value FROM preferences WHERE key = ?",
            (key.strip().lower().replace(" ", "_"),),
        ).fetchone()
        return None if row is None else (str(row[0]), str(row[1]))
    finally:
        conn.close()


def _messages_text(request: dict[str, Any]) -> str:
    chunks: list[str] = []
    for message in request.get("messages") or []:
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            chunks.append(content)
    return "\n".join(chunks)


def _system_and_context(request: dict[str, Any]) -> str:
    return _messages_text(request)


def _wipe_preference(data_dir: Path, key: str) -> None:
    store = hearth_db_store(data_dir)
    cleaned = key.strip().lower().replace(" ", "_")
    with store._lock:
        store._conn.execute("DELETE FROM preferences WHERE key = ?", (cleaned,))
        store._conn.commit()


@pytest.fixture
def preference_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    return tmp_path


def _run_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phrase: str,
    *,
    server: FakeOllamaServer,
    v1_url: str,
) -> str:
    settings = _settings(tmp_path, v1_url)
    gate = _gate(tmp_path)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", v1_url)
    return asyncio.run(chat(phrase, settings=settings, approval_gate=gate))


def _run_recall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phrase: str,
    *,
    v1_url: str,
) -> str:
    settings = _settings(tmp_path, v1_url)
    gate = _gate(tmp_path)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", v1_url)
    return asyncio.run(chat(phrase, settings=settings, approval_gate=gate))


@pytest.mark.parametrize("save_phrase,key,value", SAVE_PARAPHRASES)
def test_chat_save_recall_fresh_restart_and_negative(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preference_env: Path,
    save_phrase: str,
    key: str,
    value: str,
) -> None:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(
        ChatScript(
            replies=[
                {"content": "ignored by finalize"},
                {"content": STUB_DENY},
                {"content": STUB_DENY},
                {"content": STUB_GUESS},
            ]
        )
    )
    v1_url, _native = server.start()
    data_dir = tmp_path / "data"
    try:
        save_reply = _run_save(tmp_path, monkeypatch, save_phrase, server=server, v1_url=v1_url)
        assert value in save_reply.lower() or "Saved your preference" in save_reply
        row = _preference_row(data_dir, key)
        assert row is not None and row[1] == value
        fact = hearth_db_store(data_dir).get_preference(key)
        assert fact is not None and fact.value == value

        recall_set = RECALL_PARAPHRASES if key == "favorite_color" else RECALL_FAVOURITE_SPELLING
        for recall_phrase, recall_key, early_recall in recall_set:
            if recall_key != key:
                continue
            before = len(server.state.chat_requests)
            recall_reply = _run_recall(tmp_path, monkeypatch, recall_phrase, v1_url=v1_url)
            preference_recalled(recall_reply, fact.value, value)
            row = _preference_row(data_dir, key)
            assert row is not None and row[1] == value
            if early_recall:
                assert len(server.state.chat_requests) == before
            else:
                assert len(server.state.chat_requests) > before

        _simulate_process_restart()
        after_restart = _run_recall(
            tmp_path,
            monkeypatch,
            recall_set[0][0],
            v1_url=v1_url,
        )
        preference_recalled(after_restart, hearth_db_store(data_dir).get_preference(key).value, value)

        _wipe_preference(data_dir, key)
        assert _preference_row(data_dir, key) is None
        guessed = _run_recall(tmp_path, monkeypatch, recall_set[0][0], v1_url=v1_url)
        _require_fail(lambda: preference_recalled(guessed, None, value))
    finally:
        server.stop()


def test_recall_turn_puts_saved_preference_in_model_system_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preference_env: Path,
) -> None:
    """When durable recall is bypassed, the model request must still carry the DB row."""
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(
        ChatScript(
            replies=[
                {"content": "ignored by finalize"},
                {"content": STUB_DENY},
            ]
        )
    )
    v1_url, _native = server.start()
    data_dir = tmp_path / "data"
    try:
        monkeypatch.setattr(
            "hearth_nb.preference_turn.try_preference_recall_reply",
            lambda _text, _memory: None,
        )
        _run_save(
            tmp_path,
            monkeypatch,
            "Remember that my favorite color is green",
            server=server,
            v1_url=v1_url,
        )
        assert _preference_row(data_dir, "favorite_color") == ("favorite_color", "green")
        recall_reply = _run_recall(
            tmp_path,
            monkeypatch,
            "What is my favorite color?",
            v1_url=v1_url,
        )
        assert STUB_DENY in recall_reply
        assert len(server.state.chat_requests) >= 2
        bundle = _system_and_context(server.state.chat_requests[-1])
        assert "green" in bundle
        assert "favorite_color" in bundle or "favorite color" in bundle
    finally:
        server.stop()