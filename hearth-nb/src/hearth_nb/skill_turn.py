"""Deterministic enabled-skill invoke before the model run (HEA-169)."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.intent_router import TurnIntent, build_turn_route
from hearth_nb.skills.loader import skills_enabled_from_env
from hearth_nb.skills.registry import SkillRecord, SkillRegistry, SkillStatus
from hearth_nb.tool_prepare import SKILL_INTENT_TOOLS
from hearth_nb.turn_policy import TurnRoute, _looks_like_skill_request

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.tracing_hook import TracingHook

logger = logging.getLogger(__name__)

HEARTH_NB_SKILL_TURN_ENABLED_ENV = "HEARTH_NB_SKILL_TURN_ENABLED"

def skill_turn_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_SKILL_TURN_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _whole_word(haystack: str, needle: str) -> bool:
    if not needle:
        return False
    return re.search(rf"\b{re.escape(needle)}\b", haystack, flags=re.IGNORECASE) is not None


def match_skill_for_turn(user_text: str, registry: SkillRegistry) -> SkillRecord | None:
    """Match an enabled skill the user is asking to run (approved or stale on disk)."""
    matched = match_enabled_skill(user_text, registry.list_enabled())
    if matched is not None:
        return matched
    lowered = (user_text or "").strip().lower()
    if not lowered:
        return None
    for rec in registry.list_all():
        if rec.status != SkillStatus.ENABLED:
            continue
        sid = rec.skill_id.lower()
        if any(
            phrase in lowered
            for phrase in (
                f"invoke skill {sid}",
                f"run skill {sid}",
                f"use skill {sid}",
            )
        ):
            return rec
    return None


def match_enabled_skill(user_text: str, enabled: list[SkillRecord]) -> SkillRecord | None:
    """Pick one enabled skill when the user message clearly targets it."""
    text = (user_text or "").strip()
    if not text or not enabled:
        return None
    lowered = text.lower()
    if _looks_like_skill_request(text) and not any(
        _whole_word(lowered, rec.skill_id) or _whole_word(lowered, rec.name.strip().lower())
        for rec in enabled
    ):
        return None

    matches: list[SkillRecord] = []
    for rec in enabled:
        sid = rec.skill_id.lower()
        name = rec.name.strip().lower()
        if any(
            phrase in lowered
            for phrase in (
                f"invoke skill {sid}",
                f"run skill {sid}",
                f"use skill {sid}",
                f"run the {name} skill",
                f"use the {name} skill",
            )
        ):
            matches.append(rec)
            continue
        if _whole_word(lowered, sid):
            matches.append(rec)
            continue
        if len(name) >= 3 and name in lowered:
            matches.append(rec)
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    return max(matches, key=lambda r: len(r.name))


def skill_route_for_message(user_text: str, registry: SkillRegistry) -> TurnRoute | None:
    if not skills_enabled_from_env():
        return None
    if match_skill_for_turn(user_text, registry) is None:
        return None
    return build_turn_route(user_text, TurnIntent.SKILL)


def skill_playbook_model_user_text(user_text: str, playbook: str) -> str:
    return (
        f"{user_text.strip()}\n\n"
        "[invoke_skill — follow this playbook for your reply]\n"
        f"{playbook.strip()}"
    )


@dataclass
class SkillTurnSetup:
    model_user_text: str | None = None


async def _invoke_via_registry(
    registry: ToolRegistry | None,
    skill_registry: SkillRegistry,
    *,
    skill_id: str,
) -> str:
    if registry is not None and registry.get("invoke_skill") is not None:
        tool = registry.get("invoke_skill")
        out = await tool.execute(skill_id=skill_id)  # type: ignore[union-attr]
        return str(getattr(out, "content", None) or out or "")
    from hearth_nb.skills.loader import InvokeSkillTool

    return str(await InvokeSkillTool(skill_registry).execute(skill_id=skill_id))


async def apply_skill_turn_before_agent(
    user_text: str,
    *,
    settings: HearthSettings,
    registry: ToolRegistry | None,
    skill_registry: SkillRegistry,
    tracing_hook: TracingHook,
) -> SkillTurnSetup:
    if not skill_turn_enabled() or not skills_enabled_from_env():
        return SkillTurnSetup()
    matched = match_skill_for_turn(user_text, skill_registry)
    if matched is None:
        return SkillTurnSetup()
    body = await _invoke_via_registry(registry, skill_registry, skill_id=matched.skill_id)
    tracing_hook.record_deterministic_tool("invoke_skill", result=body)
    lowered = body.lower()
    if "needs approval again" in lowered or body.startswith("No skill"):
        return SkillTurnSetup(model_user_text=f"{user_text}\n\n[invoke_skill]\n{body}")
    if "draft" in lowered or "not approved" in lowered:
        return SkillTurnSetup(model_user_text=f"{user_text}\n\n[invoke_skill]\n{body}")
    return SkillTurnSetup(model_user_text=skill_playbook_model_user_text(user_text, body))


def augment_turn_route_for_enabled_skill(
    user_text: str,
    route: TurnRoute,
    registry: SkillRegistry,
) -> TurnRoute:
    """Offer invoke_skill on turns that target an approved enabled skill."""
    skill_route = skill_route_for_message(user_text, registry)
    if skill_route is None:
        return route
    if route.tool_allowlist is not None and route.tool_allowlist == SKILL_INTENT_TOOLS:
        return route
    return skill_route