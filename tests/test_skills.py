"""Skill registry: draft → approve → enable → invoke lifecycle."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.approvals import ApprovalGate, ImpactTag, register_default_executors
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.package import parse_skill_package, slugify_skill_id, validate_skill_id
from hearth_daemon.skills.registry import SkillRegistry, SkillStatus
from hearth_daemon.session import ConversationService


@pytest.fixture
def registry(tmp_path: Path) -> SkillRegistry:
    db = tmp_path / "hearth.db"
    skills_root = tmp_path / "skills"
    store = MemoryStore(db)
    return SkillRegistry(store, skills_root)


@pytest.fixture
def gate(registry: SkillRegistry) -> ApprovalGate:
    store = registry._memory  # noqa: SLF001
    gate = ApprovalGate(store)
    register_default_executors(gate, skill_registry=registry)
    return gate


def test_slugify_and_validate_ids() -> None:
    assert slugify_skill_id("Daily Check-In") == "daily-check-in"
    assert validate_skill_id("daily-check-in") == "daily-check-in"
    with pytest.raises(ValueError):
        validate_skill_id("Bad ID!")


def test_draft_approve_enable_writes_package(registry: SkillRegistry, gate: ApprovalGate) -> None:
    chat_id = "skills-1"
    draft = registry.create_draft(
        name="Daily check-in",
        description="Morning routine",
        instructions_md="1. Say hello.\n2. List reminders.",
    )
    assert draft.status == SkillStatus.DRAFT
    assert draft.skill_id == "daily-check-in"

    prompt = gate.request(
        chat_id,
        action_type="skill_enable",
        impact=ImpactTag.BEHAVIOR,
        summary=f"Enable skill {draft.name!r}",
        payload={"skill_id": draft.skill_id},
    )
    assert "yes" in prompt.lower()
    assert not (registry.skills_root / draft.skill_id / "SKILL.md").is_file()

    deny = gate.handle_user_reply(chat_id, "no")
    assert deny is not None
    assert registry.get(draft.skill_id).status == SkillStatus.DRAFT

    gate.request(
        chat_id,
        action_type="skill_enable",
        impact=ImpactTag.BEHAVIOR,
        summary=f"Enable skill {draft.name!r}",
        payload={"skill_id": draft.skill_id},
    )
    result = gate.handle_user_reply(chat_id, "yes")
    assert result is not None
    assert "enabled" in result.lower()

    enabled = registry.get(draft.skill_id)
    assert enabled is not None
    assert enabled.status == SkillStatus.ENABLED
    assert enabled.enabled_at is not None

    package_path = registry.skills_root / "daily-check-in"
    assert (package_path / "manifest.json").is_file()
    assert (package_path / "SKILL.md").is_file()

    on_disk = parse_skill_package(registry.skills_root, "daily-check-in")
    assert on_disk is not None
    assert "Say hello" in on_disk.instructions_md

    playbook = registry.invoke_instructions("daily-check-in")
    assert "Morning routine" in playbook
    assert "Say hello" in playbook

    with pytest.raises(KeyError):
        registry.invoke_instructions("missing-skill")


def test_draft_cannot_invoke(registry: SkillRegistry) -> None:
    registry.create_draft(
        name="Ping",
        description="Ping test",
        instructions_md="Ping.",
    )
    with pytest.raises(ValueError, match="draft"):
        registry.invoke_instructions("ping")


def test_enable_lifecycle_survives_store_reopen(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    skills_root = tmp_path / "skills"
    store = MemoryStore(db)
    registry = SkillRegistry(store, skills_root)
    gate = ApprovalGate(store)
    register_default_executors(gate, skill_registry=registry)
    draft = registry.create_draft(
        name="Weekly review",
        description="Friday wrap-up",
        instructions_md="Summarize the week.",
    )
    gate.request(
        "persist",
        action_type="skill_enable",
        impact=ImpactTag.BEHAVIOR,
        summary="Enable weekly review",
        payload={"skill_id": draft.skill_id},
    )
    store.close()

    store2 = MemoryStore(db)
    registry2 = SkillRegistry(store2, skills_root)
    gate2 = ApprovalGate(store2)
    register_default_executors(gate2, skill_registry=registry2)
    assert gate2.has_pending("persist")
    gate2.handle_user_reply("persist", "yes")
    assert registry2.get(draft.skill_id).status == SkillStatus.ENABLED
    store2.close()


def test_load_example_skill_package() -> None:
    root = Path(__file__).resolve().parents[1]
    parsed = parse_skill_package(root / "skill_packages", "daily-check-in")
    assert parsed is not None
    assert parsed.skill_id == "daily-check-in"
    assert "calendar" in parsed.instructions_md.lower()


@pytest.mark.asyncio
async def test_conversation_consumes_skill_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "hearth.db"
    skills_root = tmp_path / "skills"
    store = MemoryStore(db)
    registry = SkillRegistry(store, skills_root)
    gate = ApprovalGate(store)
    register_default_executors(gate, skill_registry=registry)
    registry.create_draft(
        name="Quick note",
        description="Capture a note",
        instructions_md="Write the note to preferences.",
    )
    gate.request(
        "chat-88",
        action_type="skill_enable",
        impact=ImpactTag.BEHAVIOR,
        summary="Enable Quick note",
        payload={"skill_id": "quick-note"},
    )

    async def _fail_chat(*_a: object, **_k: object) -> str:
        raise AssertionError("agent should not run during approval turn")

    monkeypatch.setattr("hearth_daemon.session.chat", _fail_chat)

    from hearth_daemon.config import Settings

    service = ConversationService(
        memory=store,
        approvals=gate,
        skills=registry,
        agent=object(),  # type: ignore[arg-type]
        settings=Settings(),
    )
    result = await service.handle_turn("chat-88", "yes")
    assert result.handled_as_approval
    assert registry.get("quick-note").status == SkillStatus.ENABLED