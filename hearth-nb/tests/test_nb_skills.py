"""HEA-148 part 2: strict allow-list, persisted approval hashes, fail-closed lifecycle."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.skills.allowlist import is_unknown_bundled_builtin
from hearth_nb.skills.enable import make_skill_enable_executor
from hearth_nb.skills import loader as skills_loader
from hearth_nb.skills.loader import format_enabled_skills_prompt, InvokeSkillTool, ProposeSkillTool, skill_runtime_for_data_dir
from hearth_nb.skills.registry import SkillRegistry, SkillStatus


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


def test_unknown_bundled_id_denied(registry: SkillRegistry) -> None:
    assert is_unknown_bundled_builtin("github")
    with pytest.raises(ValueError, match="bundled allow-list"):
        registry.create_draft(name="github", description="x", instructions_md="nope", skill_id="github")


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


def test_unapproved_custom_skill_denied(registry: SkillRegistry) -> None:
    registry.create_draft(name="X", description="d", instructions_md="Body.")
    registry.enable("x")
    with registry._lock:  # noqa: SLF001
        registry._conn.execute("DELETE FROM skill_allowlist")  # noqa: SLF001
        registry._conn.commit()  # noqa: SLF001
    msg = asyncio.run(InvokeSkillTool(registry).execute(skill_id="x"))
    assert "not approved" in str(msg).lower()


def test_corrupt_allowlist_state_denies_all(registry: SkillRegistry) -> None:
    registry.create_draft(name="Y", description="d", instructions_md="z")
    registry.enable("y")
    with registry._lock:  # noqa: SLF001
        registry._conn.execute("DROP TABLE skill_allowlist")  # noqa: SLF001
        registry._conn.commit()  # noqa: SLF001
    msg = asyncio.run(InvokeSkillTool(registry).execute(skill_id="y"))
    assert "denying" in str(msg).lower() or "not approved" in str(msg).lower()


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
    msg = asyncio.run(InvokeSkillTool(registry).execute(skill_id="disk"))
    assert "missing" in str(msg).lower() or "corrupt" in str(msg).lower()


def test_prompt_lists_only_approved_skills(tmp_path: Path) -> None:
    skills_loader._RUNTIMES.clear()
    runtime = skill_runtime_for_data_dir(tmp_path)
    runtime.registry.clear_all_for_eval()
    assert "(none yet)" in format_enabled_skills_prompt(runtime)
    runtime.registry.create_draft(name="Daily", description="d", instructions_md="x")
    assert "(none yet)" in format_enabled_skills_prompt(runtime)
    runtime.registry.enable("daily")
    assert "daily:" in format_enabled_skills_prompt(runtime)