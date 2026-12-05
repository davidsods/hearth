"""chat() must use approval_gate_for(settings) when no gate is passed (#169)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import build_tool_registry
from hearth_nb.tools.web import ResearchWebPageTool, SearchWebTool
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _assert_gate_wraps_pool(pool: list, gate: object) -> None:
    sealed = build_tool_registry(pool, gate=gate, chat_id="seal-check")
    for tool in pool:
        wrapped = sealed.get(tool.name)
        assert isinstance(wrapped, ApprovalGatedTool), tool.name


def test_chat_fallback_gate_wraps_every_tool_in_the_real_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    """No approval_gate on chat(): registry tools are all ApprovalGatedTool."""
    import hearth_nb.app as app_mod
    from hearth_nb.app import chat, load_settings

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_PREFERENCE_TURN_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")

    settings = load_settings()
    pool = build_hearth_tool_pool(settings)
    assert {t.name for t in pool} >= {"save_preference"}

    expected_gate = approval_gate_for(settings)
    _assert_gate_wraps_pool(pool, expected_gate)

    # Web tools are not on build_hearth_tool_pool yet (HEA-166 / #164); seal them in-test.
    web_pool = list(pool) + [SearchWebTool(), ResearchWebPageTool()]
    _assert_gate_wraps_pool(web_pool, expected_gate)

    captured_gates: list[object] = []
    real_build = app_mod.build_routed_tool_registry

    def _capturing_build(pool_in: list, **kwargs: object):
        gate = kwargs["gate"]
        captured_gates.append(gate)
        registry = real_build(pool_in, **kwargs)
        for name in registry.tool_names:
            assert isinstance(registry.get(name), ApprovalGatedTool), name
        return registry

    monkeypatch.setattr(app_mod, "build_routed_tool_registry", _capturing_build)

    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "I do not know."}]))
    prompt = "Please search the web for weather in Seattle today."
    asyncio.run(chat(prompt, settings=settings, chat_id="gate-fallback-test"))

    assert captured_gates
    assert captured_gates[0] is expected_gate