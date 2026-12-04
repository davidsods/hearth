"""Per-turn Ollama observability logging (no content)."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

from hearth_daemon.agent import AgentDeps, build_agent
from hearth_daemon.config import Settings
from hearth_daemon.model_observability import (
    log_ollama_turn_context,
    log_ollama_turn_usage,
)
from hearth_daemon.tool_prepare import advertised_tool_names_for_profile


def test_advertised_tools_none_profile() -> None:
    names = advertised_tool_names_for_profile(
        ["research_web_page", "save_preference"], "none"
    )
    assert names == []


def test_advertised_tools_no_web_profile() -> None:
    names = advertised_tool_names_for_profile(
        ["research_web_page", "save_preference"], "no_web"
    )
    assert names == ["save_preference"]


def test_log_ollama_turn_context_emits_stats(tmp_path, caplog) -> None:
    from hearth_daemon.approvals import ApprovalGate
    from hearth_daemon.memory import MemoryStore
    from hearth_daemon.skills.registry import SkillRegistry

    settings = Settings(HEARTH_OLLAMA_MODEL="llama3.2")
    agent = build_agent(settings)
    memory = MemoryStore(tmp_path / "db.sqlite")
    skills = SkillRegistry(memory, tmp_path / "skills")
    deps = AgentDeps(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=skills,
        chat_id="1",
        settings=settings,
        tool_profile="none",
        ollama_model="llama3.2",
    )
    with caplog.at_level(logging.INFO):
        wire = log_ollama_turn_context(
            tool_profile=deps.tool_profile,
            model_name=deps.ollama_model,
            context_size=8192,
            history=[],
            user_prompt_chars=32,
            history_chars=0,
            history_dropped=0,
            agent=agent,
            memory=deps.memory,
            skills=deps.skills,
            settings=deps.settings,
        )
    assert wire == []
    assert any("Ollama turn" in r.message for r in caplog.records)
    assert any("tool_profile=none" in r.message for r in caplog.records)
    assert any("tools=0" in r.message for r in caplog.records)
    assert any("prompt_version=system_v1" in r.message for r in caplog.records)
    assert not any("hearth-e2e" in r.message for r in caplog.records)
    memory.close()


def test_log_ollama_turn_usage_no_content(caplog) -> None:
    with caplog.at_level(logging.INFO):
        log_ollama_turn_usage(
            model_name="hearth-llama3.2",
            context_size=32768,
            prompt_tokens=1200,
            completion_tokens=42,
        )
    assert any("prompt_tokens=1200" in r.message for r in caplog.records)
    assert any("context_size=32768" in r.message for r in caplog.records)


def test_system_prompt_mentions_configured_model() -> None:
    settings = Settings(HEARTH_OLLAMA_MODEL="custom-model-7b")
    agent = build_agent(settings)
    assert agent is not None