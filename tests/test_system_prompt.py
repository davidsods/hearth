"""HEA-38 system prompt loader, budget, and observability."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from hearth_daemon.agent import AgentDeps, build_agent
from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.config import Settings
from hearth_daemon.eval.cases import EvalCase, check_expectation
from hearth_daemon.memory import MemoryStore
from hearth_daemon.model_observability import log_ollama_turn_context
from hearth_daemon.prompts.budget import (
    combined_prompt_and_tools_token_est,
    estimate_tool_schema_chars,
)
from hearth_daemon.prompts.loader import (
    PROMPT_VERSION,
    SYSTEM_PROMPT_CHAR_BUDGET,
    estimate_system_prompt_chars,
    estimate_token_count,
    format_user_context_block,
    load_system_prompt_template,
)
from hearth_daemon.skills.registry import SkillRegistry


def test_prompt_template_lives_in_repo() -> None:
    repo_path = Path(__file__).resolve().parents[1] / "prompts" / "system_v1.md"
    assert repo_path.is_file()
    text = load_system_prompt_template()
    assert "Layer 1" in text
    assert PROMPT_VERSION == "system_v1"


def test_user_context_respects_budget(tmp_path) -> None:
    memory = MemoryStore(tmp_path / "db.sqlite")
    try:
        for i in range(40):
            memory.set_preference(f"fact_{i}", f"value number {i}" * 5)
        block = format_user_context_block(memory, max_chars=400)
        assert len(block) <= 400
        memory.set_preference("preferred_name", "David")
        memory.set_preference("timezone", "America/Los_Angeles")
        named = format_user_context_block(memory, max_chars=500)
        assert "preferred_name" in named
        assert "timezone" in named
    finally:
        memory.close()


def test_hea41_hook_optional(tmp_path) -> None:
    memory = MemoryStore(tmp_path / "db.sqlite")

    def _hook(**_kwargs: object) -> str:
        return "Approved memory:\n- vacation: Japan 2026"

    memory.format_approved_facts_block = _hook  # type: ignore[attr-defined]
    block = format_user_context_block(memory, max_chars=800)
    assert "Approved memory" in block
    memory.close()


def test_system_prompt_fits_char_budget(tmp_path) -> None:
    settings = Settings(web_research_enabled=True)
    memory = MemoryStore(tmp_path / "db.sqlite")
    skills = SkillRegistry(memory, tmp_path / "skills")
    try:
        memory.set_preference("preferred_name", "David")
        chars = estimate_system_prompt_chars(settings, memory, skills)
        assert chars < SYSTEM_PROMPT_CHAR_BUDGET
        agent = build_agent(settings)
        tool_chars = estimate_tool_schema_chars(agent, tool_profile="all")
        combined_est = combined_prompt_and_tools_token_est(chars, tool_chars)
        assert combined_est < 3500, "system+tools should fit 4k ctx with headroom (est)"
    finally:
        memory.close()


def test_log_turn_includes_prompt_version(tmp_path, caplog) -> None:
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
        log_ollama_turn_context(
            tool_profile=deps.tool_profile,
            model_name=deps.ollama_model,
            context_size=8192,
            history=[],
            user_prompt_chars=10,
            history_chars=0,
            history_dropped=0,
            agent=agent,
            memory=deps.memory,
            skills=deps.skills,
            settings=deps.settings,
        )
    assert any(f"prompt_version={PROMPT_VERSION}" in r.message for r in caplog.records)
    assert any("system_prompt_chars=" in r.message for r in caplog.records)
    memory.close()


def test_approval_expectation_no_tool() -> None:
    case = EvalCase(
        name="approval-email",
        prompt="send email",
        expect="unavailable_no_tool",
    )
    ok, _ = check_expectation(
        case,
        "I can't send email yet.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok


def test_capabilities_overview_expectation() -> None:
    case = EvalCase(
        name="capabilities",
        prompt="What can you do?",
        expect="capabilities_overview",
    )
    ok, _ = check_expectation(
        case,
        "I'm Hearth — I can search files, remember preferences, and look things up on the web.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok
    bad, _ = check_expectation(
        case,
        "I am Hearth.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert not bad