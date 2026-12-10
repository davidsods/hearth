"""HEA-169: approved skills reach the model and invoke_skill runs reliably."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings, chat
from hearth_nb.skills.enable import make_skill_enable_executor
from hearth_nb.skills.loader import (
    ProposeSkillTool,
    format_enabled_skills_prompt,
    invoke_skill_description,
    skill_runtime_for_data_dir,
)
from hearth_nb.skills import loader as skills_loader
from hearth_nb.skills.registry import SkillRegistry
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.skill_turn import (
    apply_skill_turn_before_agent,
    augment_turn_route_for_enabled_skill,
    match_enabled_skill,
    maybe_extract_skill_proposal,
    skill_turn_enabled,
)
from hearth_nb.turn_policy import route_turn
from hearth_nb.tracing_hook import TracingHook
from hearth_nb.integrity_hook import TurnIntegrityState
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


@pytest.fixture(autouse=True)
def _skill_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_SKILLS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SKILL_TURN_ENABLED", "1")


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


def _gate(tmp_path: Path, registry: SkillRegistry) -> ApprovalGate:
    g = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    g.register_executor("skill_enable", make_skill_enable_executor(registry))
    return g


def _boot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)


def _approve_haiku_skill(tmp_path: Path) -> SkillRegistry:
    skills_loader._RUNTIMES.clear()
    runtime = skill_runtime_for_data_dir(tmp_path / "data")
    registry = runtime.registry
    gate = _gate(tmp_path, registry)
    out = asyncio.run(
        ProposeSkillTool(registry, gate, "chat").execute(
            name="Haiku",
            description="Write a 5-7-5 haiku",
            instructions="Reply with exactly one haiku in 5-7-5 syllables.",
        )
    )
    from approval_test_helpers import handle_user_reply_with_delivery

    handle_user_reply_with_delivery(gate, "chat", "yes")
    return registry


def test_match_enabled_skill_by_name(tmp_path: Path) -> None:
    nb = tmp_path / "nb"
    nb.mkdir()
    registry = SkillRegistry(nb / "skills.db", nb / "skills")
    registry.create_draft(name="Haiku", description="d", instructions_md="x")
    registry.enable("haiku")
    rec = match_enabled_skill("Please write a haiku about rain", registry.list_enabled())
    assert rec is not None
    assert rec.skill_id == "haiku"


def test_deterministic_invoke_records_tool(tmp_path: Path) -> None:
    registry = _approve_haiku_skill(tmp_path)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    state = TurnIntegrityState(user_text="Write a haiku about moss")
    hook = TracingHook(
        None,
        model_name="llama3.2",
        num_ctx=4096,
        registry=None,
        tool_profile="no_web",
        intent="skill",
    )
    setup = asyncio.run(
        apply_skill_turn_before_agent(
            "Write a haiku about moss",
            settings=settings,
            registry=None,
            skill_registry=registry,
            tracing_hook=hook,
        )
    )
    assert "invoke_skill" in hook.tools_invoked
    assert setup.model_user_text is not None
    assert "5-7-5" in setup.model_user_text


def test_invoke_denied_when_edited_without_reapproval(tmp_path: Path) -> None:
    registry = _approve_haiku_skill(tmp_path)
    skill_md = registry.skills_root / "haiku" / "SKILL.md"
    skill_md.write_text(skill_md.read_text(encoding="utf-8") + "\nEdited.\n", encoding="utf-8")
    hook = TracingHook(
        None,
        model_name="llama3.2",
        num_ctx=4096,
        registry=None,
        tool_profile="no_web",
        intent="skill",
    )
    setup = asyncio.run(
        apply_skill_turn_before_agent(
            "Invoke skill haiku",
            settings=_settings(tmp_path, "http://127.0.0.1:11434/v1"),
            registry=None,
            skill_registry=registry,
            tracing_hook=hook,
        )
    )
    assert "invoke_skill" in hook.tools_invoked
    assert setup.model_user_text is not None
    assert "needs approval again" in setup.model_user_text.lower()


def test_no_invoke_before_approval(tmp_path: Path) -> None:
    skills_loader._RUNTIMES.clear()
    runtime = skill_runtime_for_data_dir(tmp_path / "data")
    runtime.registry.create_draft(
        name="Haiku", description="d", instructions_md="Only after approval."
    )
    hook = TracingHook(
        None,
        model_name="llama3.2",
        num_ctx=4096,
        registry=None,
        tool_profile="none",
        intent="question_no_tools",
    )
    setup = asyncio.run(
        apply_skill_turn_before_agent(
            "Write a haiku",
            settings=_settings(tmp_path, "http://127.0.0.1:11434/v1"),
            registry=None,
            skill_registry=runtime.registry,
            tracing_hook=hook,
        )
    )
    assert hook.tools_invoked == []
    assert setup.model_user_text is None


def test_chat_after_approval_advertises_skill_and_invokes_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Key regression: model request lists the skill and skill_turn calls invoke_skill."""
    _approve_haiku_skill(tmp_path)
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "mist on the stone"}]))
    server.start()
    try:
        _boot(monkeypatch, tmp_path, server.base_url)
        reply = asyncio.run(
            chat(
                "Write a haiku about moss",
                settings=_settings(tmp_path, server.base_url),
            )
        )
        assert reply
        body = server.state.chat_requests[-1]
        system = next(m["content"] for m in body["messages"] if m["role"] == "system")
        assert "haiku:" in system.lower()
        assert "invoke_skill" in system.lower()
        tool_names = [t["function"]["name"] for t in body.get("tools") or []]
        assert "invoke_skill" in tool_names
        user_blob = "\n".join(
            str(m.get("content") or "") for m in body["messages"] if m.get("role") == "user"
        )
        assert "invoke_skill" in user_blob.lower()
        assert "5-7-5" in user_blob
    finally:
        server.stop()


def test_invoke_skill_description_lists_enabled_ids(tmp_path: Path) -> None:
    registry = _approve_haiku_skill(tmp_path)
    desc = invoke_skill_description(registry)
    assert "'haiku'" in desc


def test_format_enabled_skills_prompt_after_approval(tmp_path: Path) -> None:
    skills_loader._RUNTIMES.clear()
    runtime = skill_runtime_for_data_dir(tmp_path / "data")
    _approve_haiku_skill(tmp_path)
    prompt = format_enabled_skills_prompt(skill_runtime_for_data_dir(tmp_path / "data"))
    assert "haiku:" in prompt
    assert "invoke_skill" in prompt


def test_skill_turn_flag_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_SKILL_TURN_ENABLED", raising=False)
    assert not skill_turn_enabled()


def test_classify_make_skill_as_skill_intent() -> None:
    text = "make a skill that writes a haiku about the weather"
    assert classify_turn_intent(text) == TurnIntent.SKILL


def test_maybe_extract_skill_proposal_weather_haiku() -> None:
    extracted = maybe_extract_skill_proposal(
        "make a skill that writes a haiku about the weather"
    )
    assert extracted is not None
    name, description, instructions = extracted
    assert "haiku" in instructions.lower()
    assert name


def test_match_enabled_skill_use_my_phrasing(tmp_path: Path) -> None:
    nb = tmp_path / "nb"
    nb.mkdir()
    registry = SkillRegistry(nb / "skills.db", nb / "skills")
    registry.create_draft(name="Haiku", description="d", instructions_md="x")
    registry.enable("haiku")
    rec = match_enabled_skill("use my haiku skill for rain", registry.list_enabled())
    assert rec is not None
    assert rec.skill_id == "haiku"


def test_augment_route_requires_skill_turn_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _approve_haiku_skill(tmp_path)
    base = route_turn("Write a haiku about moss")
    monkeypatch.delenv("HEARTH_NB_SKILL_TURN_ENABLED", raising=False)
    assert augment_turn_route_for_enabled_skill(
        "Write a haiku about moss", base, registry
    ) == base


def test_hermetic_propose_approve_invoke_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "mist on wet stone"}]))
    server.start()
    try:
        _boot(monkeypatch, tmp_path, server.base_url)
        settings = _settings(tmp_path, server.base_url)
        from hearth_nb.channels.telegram_approvals import approval_gate_for

        gate = approval_gate_for(settings)
        propose = asyncio.run(
            chat(
                "make a skill that writes a haiku about the weather",
                settings=settings,
                approval_gate=gate,
                chat_id="roundtrip",
            )
        )
        assert "approval" in propose.lower()
        assert gate.has_pending("roundtrip")
        from approval_test_helpers import simulate_confirm_delivered_before_user_reply

        simulate_confirm_delivered_before_user_reply(gate, "roundtrip", "yes")
        approved = asyncio.run(
            chat("yes", settings=settings, approval_gate=gate, chat_id="roundtrip")
        )
        assert "enabled" in approved.lower()
        assert not gate.has_pending("roundtrip")
        invoke = asyncio.run(
            chat(
                "use my haiku skill about rain",
                settings=settings,
                approval_gate=gate,
                chat_id="roundtrip",
            )
        )
        assert invoke
        body = server.state.chat_requests[-1]
        user_blob = "\n".join(
            str(m.get("content") or "") for m in body["messages"] if m.get("role") == "user"
        )
        assert "invoke_skill" in user_blob.lower()
        assert "5-7-5" in user_blob or "haiku" in user_blob.lower()
    finally:
        server.stop()


def test_skill_turn_flags_off_skips_deterministic_propose_and_invoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_NB_SKILL_TURN_ENABLED", raising=False)
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "plain chat"}]))
    server.start()
    try:
        _boot(monkeypatch, tmp_path, server.base_url)
        settings = _settings(tmp_path, server.base_url)
        _approve_haiku_skill(tmp_path)
        reply = asyncio.run(
            chat("Write a haiku about moss", settings=_settings(tmp_path, server.base_url))
        )
        assert reply
        body = server.state.chat_requests[-1]
        tool_names = [t["function"]["name"] for t in body.get("tools") or []]
        user_blob = "\n".join(
            str(m.get("content") or "") for m in body["messages"] if m.get("role") == "user"
        )
        assert "invoke_skill" not in user_blob.lower()
        assert "invoke_skill" not in tool_names
    finally:
        server.stop()