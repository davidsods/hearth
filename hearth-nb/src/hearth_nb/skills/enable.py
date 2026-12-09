"""Approval executor for enabling a proposed skill (behavior change)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hearth_nb.skills.registry import SkillRegistry


def make_skill_enable_executor(registry: SkillRegistry):
    """Return an ApprovalGate executor for ``action_type=skill_enable``."""

    def execute_skill_enable(payload: dict[str, Any]) -> str:
        skill_id = str(payload.get("skill_id", "")).strip()
        if not skill_id:
            raise ValueError("skill_enable payload requires skill_id")
        record = registry.enable(skill_id)
        if record.proposed_by == "routine":
            return f"Turned on the routine '{record.name}'. {record.description}"
        return (
            f"Enabled skill **{record.name}** (`{record.skill_id}`). "
            f"You can run it later with the invoke_skill tool."
        )

    return execute_skill_enable
