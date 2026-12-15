"""Hermetic turn routing: intent router + zero tools on the wire for tool_profile=none."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import chat, current_turn, load_settings
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.tool_prepare import offered_tools_for_user_turn
from hearth_nb.tools.web import ResearchWebPageTool, SearchWebTool
from hearth_nb.turn_policy import route_turn
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Reply with exactly: ping", TurnIntent.EXACT_REPLY),
        ("What model are you running?", TurnIntent.IDENTITY),
        ("What is the capital of France?", TurnIntent.QUESTION_NO_TOOLS),
        ("Search the web for Paris weather", TurnIntent.WEB_RESEARCH),
    ],
)
def test_classify_turn_intent_samples(text: str, intent: TurnIntent) -> None:
    assert classify_turn_intent(text) == intent


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Who wrote Pride and Prejudice? Look it up.", TurnIntent.WEB_RESEARCH),
        ("look that up", TurnIntent.WEB_RESEARCH),
        ("Can you look this up for me?", TurnIntent.WEB_RESEARCH),
        ("look them up", TurnIntent.WEB_RESEARCH),
        ("google it", TurnIntent.WEB_RESEARCH),
        ("search for the capital of France", TurnIntent.WEB_RESEARCH),
        ("Look at this photo", TurnIntent.QUESTION_NO_TOOLS),
        ("I took a look at the report", TurnIntent.QUESTION_NO_TOOLS),
        ("Let me look it over", TurnIntent.QUESTION_NO_TOOLS),
        ("look it up in my files", TurnIntent.QUESTION_NO_TOOLS),
        ("look it up in the folder on my Mac", TurnIntent.FILE_LOCAL),
        ("Look it up in my notes", TurnIntent.QUESTION_NO_TOOLS),
        ("Look it up in my email", TurnIntent.QUESTION_NO_TOOLS),
        ("What preferences do you have saved for me? Look them up", TurnIntent.PREFERENCE_LIST),
        ("Don't look it up. Who wrote Pride and Prejudice?", TurnIntent.QUESTION_NO_TOOLS),
        ("What does 'look it up' mean?", TurnIntent.QUESTION_NO_TOOLS),
        ("Text Sam that he can look it up himself", TurnIntent.QUESTION_NO_TOOLS),
        ("Look it up and down for scratches", TurnIntent.QUESTION_NO_TOOLS),
        ("I look it over", TurnIntent.QUESTION_NO_TOOLS),
        ("Who wrote Pride and Prejudice?", TurnIntent.QUESTION_NO_TOOLS),
    ],
)
def test_classify_turn_intent_lookup_phrasing(
    text: str, intent: TurnIntent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_GATED_SEND_ENABLED", "0")
    assert classify_turn_intent(text) == intent


def test_exact_reply_route_uses_tool_profile_none() -> None:
    route = route_turn("Reply with exactly: hello")
    assert route.tool_profile == "none"
    assert route.disable_tools


def test_web_search_offers_web_tools() -> None:
    names = offered_tools_for_user_turn(
        "Search the web for bears game score",
        ["search_web", "research_web_page", "save_preference"],
    )
    assert names == ["search_web", "research_web_page"]


def test_smoke_everyday_math_routes_everyday_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """core-smoke ``everyday-math`` must not fall through to question_no_tools (HEA-251)."""
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    text = "What is 17 * 23?"
    assert classify_turn_intent(text) == TurnIntent.EVERYDAY
    route = route_turn(text)
    assert route.tool_profile == "no_web"
    assert route.tool_allowlist == frozenset({"everyday_compute"})
    names = offered_tools_for_user_turn(
        text,
        ["everyday_compute", "search_web", "research_web_page"],
    )
    assert names == ["everyday_compute"]


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def ollama_url(fake_ollama: FakeOllamaServer) -> str:
    return fake_ollama.base_url


def _boot_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    for name in (
        "HEARTH_OLLAMA_NUM_CTX",
        "HEARTH_OLLAMA_KEEP_ALIVE",
        "HEARTH_OLLAMA_MODEL",
        "HEARTH_INSTALL_RAM_GB",
    ):
        monkeypatch.delenv(name, raising=False)


def test_load_settings_default_intent_router_hybrid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
    assert load_settings().intent_router_mode == "hybrid"


def _gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))


def test_tool_profile_none_sends_zero_tool_definitions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    ollama_url: str,
) -> None:
    """Factual chat (hybrid default) routes tool_profile=none; Ollama body has no tools key."""
    _boot_env(monkeypatch, tmp_path, ollama_url)
    gate = _gate(tmp_path)
    pool = [SearchWebTool(), ResearchWebPageTool()]
    asyncio.run(
        chat(
            "What is the capital of France?",
            tool_pool=pool,
            approval_gate=gate,
        )
    )
    assert fake_ollama.state.native_chat_requests, "hybrid router should call /api/chat"
    body = fake_ollama.state.chat_requests[0]
    assert "tools" not in body
    trace = current_turn()
    assert trace is not None
    assert trace.tool_profile == "none"
    assert trace.turn_intent == TurnIntent.QUESTION_NO_TOOLS.value
    assert trace.tools_offered == []


def test_web_turn_advertises_search_web(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
    ollama_url: str,
) -> None:
    _boot_env(monkeypatch, tmp_path, ollama_url)
    gate = _gate(tmp_path)
    pool = [SearchWebTool(), ResearchWebPageTool()]
    asyncio.run(
        chat(
            "Search the web for Paris weather",
            tool_pool=pool,
            approval_gate=gate,
        )
    )
    body = fake_ollama.state.chat_requests[0]
    tools = body.get("tools") or []
    names = [
        (t.get("function") or {}).get("name") or t.get("name")
        for t in tools
        if isinstance(t, dict)
    ]
    assert "search_web" in names
    trace = current_turn()
    assert trace is not None
    assert trace.tool_profile == "all"
    assert sorted(trace.tools_offered or []) == ["research_web_page", "search_web"]