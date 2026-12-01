"""Agent tools for proposing, listing, and invoking skills."""

from __future__ import annotations

from pydantic_ai import Agent, RunContext

from hearth_daemon.agent import AgentDeps
from hearth_daemon.approvals import ImpactTag
from hearth_daemon.config import Settings


def register_skill_tools(agent: Agent[AgentDeps, str], settings: Settings) -> None:
    @agent.tool
    def propose_skill(
        ctx: RunContext[AgentDeps],
        name: str,
        description: str,
        instructions: str,
    ) -> str:
        """Propose a new reusable skill/routine. BEHAVIOR change — requires user yes before enabling.

        Creates a draft skill and asks the user to approve before it affects future behavior.
        After approval, the user (or you) can invoke it with `invoke_skill`.

        Args:
            name: Short skill name (e.g. Daily check-in).
            description: One-line what the skill does.
            instructions: Markdown steps the agent should follow when the skill runs.
        """
        record = ctx.deps.skills.create_draft(
            name=name,
            description=description,
            instructions_md=instructions,
            proposed_by="agent",
        )
        summary = (
            f"Enable skill {record.name!r} ({record.skill_id}): {record.description}"
        )
        prompt = ctx.deps.approvals.request(
            ctx.deps.chat_id,
            action_type="skill_enable",
            impact=ImpactTag.BEHAVIOR,
            summary=summary,
            payload={"skill_id": record.skill_id, "name": record.name},
        )
        return (
            "APPROVAL_REQUIRED — this changes my behavior when the skill is enabled. "
            f"Tell the user: {prompt}"
        )

    @agent.tool
    def list_skills(ctx: RunContext[AgentDeps]) -> str:
        """List skills in the registry (draft, enabled, disabled)."""
        records = ctx.deps.skills.list_all()
        if not records:
            return "No skills in the registry yet."
        lines = []
        for rec in records:
            lines.append(
                f"- {rec.skill_id} [{rec.status.value}]: {rec.name} — {rec.description}"
            )
        return "\n".join(lines)

    @agent.tool
    def invoke_skill(ctx: RunContext[AgentDeps], skill_id: str) -> str:
        """Run an enabled skill by id — returns its instruction playbook to follow.

        Args:
            skill_id: Registry id (e.g. daily-check-in).
        """
        try:
            return ctx.deps.skills.invoke_instructions(skill_id)
        except KeyError:
            return f"No skill with id {skill_id!r}. Use list_skills to see available skills."
        except ValueError as exc:
            return str(exc)

    _ = settings  # reserved for future skill dir overrides in tools