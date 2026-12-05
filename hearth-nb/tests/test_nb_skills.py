"""HEA-148 part 2: fail-closed approve-before-enable skill lifecycle."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.skills.allowlist import skill_id_allowlisted
from hearth_nb.skills.enable import make_skill_enable_executor
from hearth_nb.skills import loader as skills_loader
from hearth_nb.skills.loader import format_enabled_skills_prompt, skill_runtime_for_data_dir
from hearth_nb.skills.registry import SkillRegistry, SkillStatus, parse_skill_package
from hearth_nb.skills.loader import InvokeSkillTool, ProposeSkillTool


@pytest.fixture
def registry(tmp_path: Path) -> SkillRegistry:
    nb = tmp_path / "nb"
    nb.mkdir()
    return SkillRegistry(nb / "skills.db", nb / "skills")


@pytest.fixture
def gate(registry: SkillRegistry, tmp_path: Path) -> ApprovalGate:
    g = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    g.register_executor("skill_enable", make_skill_enable_executor(registry))
    return g


def test_draft_cannot_invoke(registry: SkillRegistry) -> None:
    registry.create_draft(name="Ping", description="d", instructions_md="Ping.")
    msg = asyncio.run(InvokeSkillTool(registry).execute(skill_id="ping"))
    assert "draft" in str(msg).lower()


def test_unknown_skill_cannot_invoke(registry: SkillRegistry) -> None:
    msg = asyncio.run(InvokeSkillTool(registry).execute(skill_id="missing"))
    assert "No skill" in str(msg)


def test_decline_leaves_skill_disabled(registry: SkillRegistry, gate: ApprovalGate) -> None:
    chat_id = "decline"
    asyncio.run(
        ProposeSkillTool(registry, gate, chat_id).execute(
            name="Daily", description="d", instructions="Say hello."
        )
    )
    gate.handle_user_reply(chat_id, "no")
    rec = registry.get("daily")
    assert rec is not None and rec.status == SkillStatus.DRAFT
    msg = asyncio.run(InvokeSkillTool(registry).execute(skill_id="daily"))
    assert "draft" in str(msg).lower()


def test_approve_then_invoke(registry: SkillRegistry, gate: ApprovalGate) -> None:
    chat_id = "ok"
    out = asyncio.run(
        ProposeSkillTool(registry, gate, chat_id).execute(
            name="Daily", description="d", instructions="Say hello."
        )
    )
    assert "APPROVAL_REQUIRED" in str(out)
    assert "enabled" in (gate.handle_user_reply(chat_id, "yes") or "").lower()
    playbook = asyncio.run(InvokeSkillTool(registry).execute(skill_id="daily"))
    assert "Say hello" in str(playbook)


def test_non_allowlisted_enable_rejected(registry: SkillRegistry, gate: ApprovalGate) -> None:
    assert not skill_id_allowlisted("github")
    with pytest.raises(ValueError, match="not allowlisted"):
        registry.create_draft(
            name="github",
            description="bad",
            instructions_md="nope",
            skill_id="github",
        )
    gate.request(
        "x",
        action_type="skill_enable",
        impact=ImpactTag.BEHAVIOR,
        summary="enable github",
        payload={"skill_id": "github"},
    )
    with pytest.raises(ValueError, match="not allowlisted"):
        gate.handle_user_reply("x", "yes")


def test_corrupt_registry_status_fails_closed(registry: SkillRegistry) -> None:
    registry.create_draft(name="Ping", description="d", instructions_md="x")
    with registry._lock:  # noqa: SLF001
        registry._conn.execute("UPDATE skills SET status='broken' WHERE id='ping'")  # noqa: SLF001
        registry._conn.commit()  # noqa: SLF001
    with pytest.raises(ValueError, match="Corrupt registry"):
        registry.list_all()


def test_enabled_missing_on_disk_package(registry: SkillRegistry) -> None:
    registry.create_draft(name="Disk", description="d", instructions_md="Body.")
    registry.enable("disk")
    shutil.rmtree(registry.skills_root / "disk")
    with pytest.raises(ValueError, match="missing or corrupt"):
        registry.invoke_instructions("disk")


def test_prompt_lists_only_approved_skills(tmp_path: Path) -> None:
    skills_loader._RUNTIMES.clear()
    runtime = skill_runtime_for_data_dir(tmp_path)
    runtime.registry.clear_all_for_eval()
    assert "(none yet)" in format_enabled_skills_prompt(runtime)
    runtime.registry.create_draft(name="Daily", description="d", instructions_md="x")
    assert "(none yet)" in format_enabled_skills_prompt(runtime)
    runtime.registry.enable("daily")
    assert "daily:" in format_enabled_skills_prompt(runtime)
