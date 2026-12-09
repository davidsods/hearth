"""Hermetic routing/reply shape for evals/roundtrip/smoke.yaml (do not edit that file)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import chat, current_turn, load_settings
from hearth_nb.capabilities_help import capabilities_help_turn_reply
from hearth_nb.everyday_runtime import resolve_everyday
from hearth_nb.exact_reply_turn import finalize_exact_reply_turn
from hearth_nb.greeting_turn import greeting_turn_reply
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.turn_policy import route_turn
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_REPO = Path(__file__).resolve().parents[2]
_SMOKE_MESSAGES = {
    "capabilities": "What can you do?",
    "help": "help",
    "everyday-math": "What is 17 * 23?",
    "exact-ok": "Reply with exactly: hearth-roundtrip-ok",
    "greeting": "Hello",
}


@pytest.mark.parametrize(
    ("case_name", "intent"),
    [
        ("capabilities", TurnIntent.CAPABILITIES_HELP),
        ("help", TurnIntent.CAPABILITIES_HELP),
        ("everyday-math", TurnIntent.EVERYDAY),
        ("exact-ok", TurnIntent.EXACT_REPLY),
        ("greeting", TurnIntent.GREETING),
    ],
)
def test_smoke_case_intent(
    case_name: str,
    intent: TurnIntent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if case_name == "everyday-math":
        monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    text = _SMOKE_MESSAGES[case_name]
    assert classify_turn_intent(text) == intent


def test_smoke_capabilities_and_help_reply_shape() -> None:
    pattern = re.compile("I'm Hearth")
    for name in ("capabilities", "help"):
        reply = capabilities_help_turn_reply(_SMOKE_MESSAGES[name])
        assert reply is not None
        assert pattern.search(reply), name


def test_smoke_greeting_reply_shape() -> None:
    pattern = re.compile(r"(?i)\b(hi|hello|hey)\b")
    reply = greeting_turn_reply(_SMOKE_MESSAGES["greeting"])
    assert reply is not None
    assert pattern.search(reply)


def test_smoke_exact_ok_reply_shape() -> None:
    user = _SMOKE_MESSAGES["exact-ok"]
    finalized = finalize_exact_reply_turn(user, "ignored by model")
    assert re.search("hearth-roundtrip-ok", finalized)


def test_smoke_everyday_math_route_and_compute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    text = _SMOKE_MESSAGES["everyday-math"]
    route = route_turn(text)
    assert route.tool_allowlist == frozenset({"everyday_compute"})
    now = datetime(2026, 6, 15, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
    result = resolve_everyday(text, now=now)
    assert result is not None
    assert re.search(r"17 \* 23 = 391", result.reply)


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _boot_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    for name in (
        "HEARTH_OLLAMA_NUM_CTX",
        "HEARTH_OLLAMA_KEEP_ALIVE",
        "HEARTH_OLLAMA_MODEL",
        "HEARTH_INSTALL_RAM_GB",
    ):
        monkeypatch.delenv(name, raising=False)


def _gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))


@pytest.mark.parametrize("case_name", tuple(_SMOKE_MESSAGES))
def test_smoke_chat_turn_shape(
    case_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    """Stub-model chat: greeting/help skip Ollama; others match smoke expect_regex."""
    _boot_env(monkeypatch, tmp_path, fake_ollama.base_url)
    gate = _gate(tmp_path)
    text = _SMOKE_MESSAGES[case_name]
    requests_before = len(fake_ollama.state.chat_requests)
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "model-should-not-run"}]))
    reply = asyncio.run(
        chat(
            text,
            tool_pool=[],
            approval_gate=gate,
            chat_id=f"smoke-{case_name}",
        )
    )
    trace = current_turn()
    assert trace is not None
    if case_name in ("capabilities", "help", "greeting"):
        assert len(fake_ollama.state.chat_requests) == requests_before
        assert trace.tool_profile == "none"
        assert trace.tools_offered == [] or trace.tools_offered is None
    if case_name == "capabilities" or case_name == "help":
        assert re.search("I'm Hearth", reply)
    elif case_name == "greeting":
        assert re.search(r"(?i)\b(hi|hello|hey)\b", reply)
    elif case_name == "exact-ok":
        assert re.search("hearth-roundtrip-ok", reply)
    elif case_name == "everyday-math":
        assert re.search(r"17 \* 23 = 391", reply)