"""Hermetic save_preference invocations matching the agent tool loop."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from pathlib import Path

import pytest
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import load_settings
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.types import InboundDocument
from hearth_nb.document_memory import hearth_db_store, resolve_hearth_db_path
from hearth_nb.preference_turn import SavePreferenceTool as TurnSavePreferenceTool
from hearth_nb.reminders.runtime import ReminderTurnContext, set_reminder_turn_context
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.tools.local import SavePreferenceTool as LocalSavePreferenceTool
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import build_routed_tool_registry
from hearth_nb.turn_policy import route_turn
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_ROUNDTRIP_PREF = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "fixtures"
    / "roundtrip"
    / "hearth-roundtrip-preference.txt"
)
_CAPTION = "Remember my units from this file."
_SAVED = re.compile(r"^Saved preference\s+(\S+)=(.*)$", re.IGNORECASE)


def _settings_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_OLLAMA_API_KEY", "ollama")


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.mark.parametrize("preference_turn_flag", ["0", "1"])
def test_document_preference_value_in_file_via_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    preference_turn_flag: str,
) -> None:
    """Document Q&A round trip: value only in file, tool called like nanobot registry."""
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", preference_turn_flag)
    fake_ollama.state.set_chat_script(
        ChatScript(
            replies=[
                {
                    "tool_calls": [
                        {
                            "id": "call_pref",
                            "type": "function",
                            "function": {
                                "name": "save_preference",
                                "arguments": '{"key":"units","value":"metric"}',
                            },
                        }
                    ]
                }
            ]
        )
    )
    fake_ollama.state.push_chat_script(
        ChatScript(replies=[{"content": "I'll remember you prefer metric units."}])
    )
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    path = tmp_path / "units.txt"
    path.write_text(_ROUNDTRIP_PREF.read_text(encoding="utf-8"), encoding="utf-8")
    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings,
            f"chat-pref-{preference_turn_flag}",
            _CAPTION,
            InboundDocument(
                filename=path.name,
                file_key=f"units-{preference_turn_flag}",
                path=path,
                declared_bytes=path.stat().st_size,
            ),
            approval_gate=gate,
        )
    )
    assert "didn't save" not in reply.lower()
    store = hearth_db_store(settings.data_dir)
    fact = store.get_preference("units")
    assert fact is not None
    assert fact.value == "metric"
    if preference_turn_flag == "0":
        hearth_db = resolve_hearth_db_path(settings.data_dir)
        assert hearth_db.is_file()
        row = sqlite3.connect(hearth_db).execute(
            "SELECT value FROM preferences WHERE key = ?", ("units",)
        ).fetchone()
        assert row is not None and row[0] == "metric"


def test_registry_coerces_model_preference_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))

    async def _run() -> str:
        registry = build_routed_tool_registry(
            build_hearth_tool_pool(),
            user_text=_CAPTION,
            route=route_turn(_CAPTION),
            gate=gate,
            chat_id="alias-chat",
        )
        set_reminder_turn_context(
            ReminderTurnContext(
                chat_id="alias-chat",
                user_turn_text=_CAPTION,
                untrusted_document_text="Preferred units: metric.",
            )
        )
        out = await registry.execute(
            "save_preference",
            {"preference_key": "units", "preference_value": "metric"},
        )
        return str(out)

    body = asyncio.run(_run())
    match = _SAVED.match(body.strip())
    assert match is not None
    assert hearth_db_store(tmp_path / "data").get_preference("units") is not None


@pytest.mark.parametrize(
    ("tool_cls",),
    [(LocalSavePreferenceTool,), (TurnSavePreferenceTool,)],
)
def test_gated_tool_execute_matches_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_cls: type
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    from hearth_nb.preference_turn import bind_preference_turn_memory

    async def _run() -> str:
        store = hearth_db_store(tmp_path / "data")
        bind_preference_turn_memory(store)
        set_reminder_turn_context(
            ReminderTurnContext(
                chat_id="gated",
                user_turn_text=_CAPTION,
                untrusted_document_text="Preferred units: metric.",
            )
        )
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
        wrapped = ApprovalGatedTool(tool_cls(), gate=gate, chat_id="gated", impact=None)
        result = await wrapped.execute(key="units", value="metric")
        return str(result)

    assert asyncio.run(_run()).startswith("Saved preference")
    assert resolve_hearth_db_path(tmp_path / "data").is_file()