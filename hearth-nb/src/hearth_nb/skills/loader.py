"""Nanobot SkillsLoader (MIT nanobot-ai 0.4.2) with Hearth bundled-skill allow-list."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nanobot.agent.skill_metadata import BUILTIN_SKILLS_DIR
from nanobot.agent.skills import SkillsLoader
from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.skills.allowlist import ALLOWED_BUNDLED_SKILLS
from hearth_nb.skills.enable import make_skill_enable_executor
from hearth_nb.skills.registry import SkillRegistry, SkillStatus, slugify_skill_id

def invoke_skill_description(registry: SkillRegistry) -> str:
    enabled = registry.list_enabled()
    base = (
        "Load an enabled skill playbook by id. Call this before following skill instructions; "
        "do not improvise the playbook."
    )
    if not enabled:
        return base + " No skills are enabled yet."
    ids = ", ".join(f"{s.skill_id!r}" for s in enabled)
    return f"{base} Enabled skill ids: {ids}."

HEARTH_NB_SKILLS_ENABLED_ENV = "HEARTH_NB_SKILLS_ENABLED"


def skills_enabled_from_env() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_SKILLS_ENABLED_ENV)


class HearthSkillsLoader(SkillsLoader):
    """Refuse ClawHub / workspace install aliases (remote hub off)."""

    def _skill_aliases(self) -> dict[str, str]:
        return {}


def make_hearth_skills_loader(workspace: Path) -> HearthSkillsLoader:
    disabled: set[str] = set()
    if BUILTIN_SKILLS_DIR.is_dir():
        disabled.update(
            p.name for p in BUILTIN_SKILLS_DIR.iterdir() if p.is_dir() and p.name not in ALLOWED_BUNDLED_SKILLS
        )
    return HearthSkillsLoader(
        workspace,
        builtin_skills_dir=BUILTIN_SKILLS_DIR,
        disabled_skills=disabled,
    )


@dataclass
class SkillRuntime:
    registry: SkillRegistry
    loader: HearthSkillsLoader


_RUNTIMES: dict[str, SkillRuntime] = {}


def skill_runtime_for_data_dir(data_dir: Path) -> SkillRuntime:
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import recheck_research_fixture_path

        recheck_research_fixture_path(data_dir / "nb" / "skills", label="nb/skills")
    key = str(data_dir.resolve())
    cached = _RUNTIMES.get(key)
    if cached is not None:
        return cached
    from hearth_nb.store.db import get_hearth_db, resolve_hearth_db_path

    nb = data_dir / "nb"
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import recheck_research_fixture_path

        recheck_research_fixture_path(nb / "skills", label="nb/skills")
    nb.mkdir(parents=True, exist_ok=True)
    get_hearth_db(data_dir)
    runtime = SkillRuntime(
        SkillRegistry(resolve_hearth_db_path(data_dir), nb / "skills"),
        make_hearth_skills_loader(nb),
    )
    _RUNTIMES[key] = runtime
    return runtime


def register_skill_enable_executor(gate: ApprovalGate, data_dir: Path) -> SkillRegistry:
    registry = skill_runtime_for_data_dir(data_dir).registry
    gate.register_executor("skill_enable", make_skill_enable_executor(registry))
    return registry


def format_enabled_skills_prompt(runtime: SkillRuntime) -> str:
    # Routines run from code (skills/routines.py), never as model playbooks.
    enabled = [s for s in runtime.registry.list_enabled() if s.proposed_by != "routine"]
    lines = [
        "Enabled skills (user-approved). For a task that uses one of these, "
        "call invoke_skill(skill_id=...) before following its playbook:"
    ]
    if enabled:
        lines.extend(f"- {s.skill_id}: {s.name} — {s.description}" for s in enabled)
    else:
        lines.append("(none yet)")
    return "\n".join(lines)


class ProposeSkillTool(Tool):
    name = "propose_skill"
    description = "Propose a skill; needs user yes (behavior) before enable."

    def __init__(self, registry: SkillRegistry, gate: ApprovalGate, chat_id: str) -> None:
        self._registry, self._gate, self._chat_id = registry, gate, chat_id

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"name": {"type": "string"}, "description": {"type": "string"}, "instructions": {"type": "string"}},
            "required": ["name", "description", "instructions"],
        }

    async def execute(self, *, name: str, description: str, instructions: str, **_: Any) -> ToolResult:
        sid = slugify_skill_id(name)
        existing = self._registry.get(sid)
        if existing:
            if existing.status == SkillStatus.DRAFT:
                return ToolResult(f"Draft {existing.skill_id!r} is already waiting for approval.")
            if existing.status == SkillStatus.ENABLED and self._registry.skill_needs_reapproval(sid):
                summary = (
                    f"Re-approve skill {existing.name!r} ({existing.skill_id}) "
                    "after its on-disk content changed"
                )
                prompt = self._gate.request(
                    self._chat_id,
                    action_type="skill_enable",
                    impact=ImpactTag.BEHAVIOR,
                    summary=summary,
                    payload={"skill_id": existing.skill_id, "name": existing.name},
                )
                return ToolResult("APPROVAL_REQUIRED — behavior change. Tell the user: " + prompt)
            return ToolResult(f"Skill {sid!r} exists ({existing.status.value}).")
        try:
            rec = self._registry.create_draft(
                name=name, description=description, instructions_md=instructions, skill_id=sid
            )
        except ValueError as exc:
            return ToolResult(str(exc))
        summary = f"Enable skill {rec.name!r} ({rec.skill_id}): {rec.description}"
        prompt = self._gate.request(
            self._chat_id,
            action_type="skill_enable",
            impact=ImpactTag.BEHAVIOR,
            summary=summary,
            payload={"skill_id": rec.skill_id, "name": rec.name},
        )
        return ToolResult("APPROVAL_REQUIRED — behavior change. Tell the user: " + prompt)


class ListSkillsTool(Tool):
    name, description = "list_skills", "List registry skills and status."

    def __init__(self, registry: SkillRegistry) -> None:
        self._registry = registry

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **_: Any) -> ToolResult:
        rows = self._registry.list_all()
        if not rows:
            return ToolResult("No skills in the registry yet.")
        return ToolResult("\n".join(f"- {r.skill_id} [{r.status.value}]: {r.name}" for r in rows))


class InvokeSkillTool(Tool):
    name = "invoke_skill"

    def __init__(self, registry: SkillRegistry) -> None:
        self._registry = registry

    @property
    def description(self) -> str:
        return invoke_skill_description(self._registry)

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"skill_id": {"type": "string"}}, "required": ["skill_id"]}

    async def execute(self, *, skill_id: str, **_: Any) -> ToolResult:
        try:
            return ToolResult(self._registry.invoke_instructions(skill_id))
        except KeyError:
            return ToolResult(f"No skill {skill_id!r}.")
        except ValueError as exc:
            return ToolResult(str(exc))


def build_wrapped_skill_tools(registry: SkillRegistry, *, gate: ApprovalGate, chat_id: str) -> list[Tool]:
    from hearth_nb.tools.gated import ApprovalGatedTool

    raw = [ProposeSkillTool(registry, gate, chat_id), ListSkillsTool(registry), InvokeSkillTool(registry)]
    return [ApprovalGatedTool(t, gate=gate, chat_id=chat_id, impact=None) for t in raw]
