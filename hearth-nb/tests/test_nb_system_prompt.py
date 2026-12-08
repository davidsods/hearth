"""HEA-138 part 2: hearth-nb system_v1 prompt on the Ollama wire (hermetic fake)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.app import HEARTH_NB_CONTEXT_MAX_OUTPUT_RESERVE, chat
from hearth_nb.prompts.loader import (
    PROMPT_VERSION,
    SMALLEST_RUNTIME_NUM_CTX,
    TYPICAL_USER_MESSAGE_HEADROOM_CHARS,
    compose_hearth_system_prompt,
    estimate_turn_prompt_tokens,
    load_system_prompt_template,
    worst_case_offered_tool_names,
)
from nanobot.providers.base import CONTEXT_SAFETY_BUFFER
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

# Nanobot ContextBuilder identity / memory / tool contract (must not appear on the wire).
_NANOBOT_LEAK_MARKERS = (
    "Tool Usage Notes",
    "Nanobot's agent workspace",
    "# Long-term Memory",
    "memory/MEMORY.md",
    "agent/tool_contract",
)


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)


def _system_text(body: dict) -> str:
    messages = body.get("messages") or []
    system_parts = [
        str(m.get("content", ""))
        for m in messages
        if m.get("role") == "system"
    ]
    assert system_parts, "expected exactly one system message from hearth prompt loader"
    return "\n".join(system_parts)


def test_chat_request_uses_system_v1_not_nanobot_templates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _env(monkeypatch, tmp_path, fake_ollama.base_url)
    template = load_system_prompt_template()
    asyncio.run(chat("Say hi"))
    body = fake_ollama.state.chat_requests[-1]
    system = _system_text(body)
    assert PROMPT_VERSION in template
    assert "You are Hearth, a private personal assistant" in system
    assert "Runtime (authoritative):" in system
    assert "Working tools (only these may be offered when needed):" in system
    for marker in _NANOBOT_LEAK_MARKERS:
        assert marker not in system
    assert "tools" not in body


def test_worst_case_prompt_fits_smallest_num_ctx_tier_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """system_v1 + reserve + typical user fits 4096 ctx (lowest RAM / Settings default)."""
    from hearth_nb.app import load_settings
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
    from hearth_nb.tools.registry import build_routed_tool_registry
    from hearth_nb.tools.web import ResearchWebPageTool, SearchWebTool
    from hearth_nb.turn_policy import TurnRoute

    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    settings = load_settings()
    names = worst_case_offered_tool_names()
    system = compose_hearth_system_prompt(settings, offered_tool_names=names)
    user = "x" * TYPICAL_USER_MESSAGE_HEADROOM_CHARS
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    route = TurnRoute(tool_profile="all", tool_allowlist=frozenset(names))
    reg = build_routed_tool_registry(
        [SearchWebTool(), ResearchWebPageTool()],
        user_text="search the web for today news",
        route=route,
        gate=gate,
        chat_id="budget-test",
    )
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    estimated = estimate_turn_prompt_tokens(messages, reg.get_definitions())
    budget = (
        SMALLEST_RUNTIME_NUM_CTX
        - HEARTH_NB_CONTEXT_MAX_OUTPUT_RESERVE
        - CONTEXT_SAFETY_BUFFER
    )
    assert estimated <= budget, (
        f"estimated {estimated} tokens (chars÷4) exceeds nanobot input budget {budget} "
        f"at num_ctx={SMALLEST_RUNTIME_NUM_CTX}"
    )


def test_tool_profile_none_lists_no_working_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _env(monkeypatch, tmp_path, fake_ollama.base_url)
    asyncio.run(chat("What is the capital of France?"))
    body = fake_ollama.state.chat_requests[-1]
    system = _system_text(body)
    assert "(none this turn)" in system
    assert "tools" not in body