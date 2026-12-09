"""Deterministic skill propose/invoke before the model run (HEA-169)."""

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
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.app import HearthSettings
    from hearth_nb.tracing_hook import TracingHook

logger = logging.getLogger(__name__)

HEARTH_NB_SKILL_TURN_ENABLED_ENV = "HEARTH_NB_SKILL_TURN_ENABLED"

_PROPOSE_SKILL_RE = re.compile(
    r"(?i)\b(?:make|create|build)\s+(?:me\s+)?(?:a\s+)?(?:new\s+)?skill\s+(?:that\s+)?(.+?)\s*$"
)
_USE_MY_SKILL_RE = re.compile(r"(?i)\buse my (.+?) skill\b")


def skill_turn_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_SKILL_TURN_ENABLED_ENV)


def skill_turn_flags_active() -> bool:
    return skill_turn_enabled() and skills_enabled_from_env()


def _whole_word(haystack: str, needle: str) -> bool:
    if not needle:
        return False
    return re.search(rf"\b{re.escape(needle)}\b", haystack, flags=re.IGNORECASE) is not None


def maybe_extract_skill_proposal(text: str) -> tuple[str, str, str] | None:
    """Parse name, description, instructions from 'make/create a skill that …' phrasing."""
    stripped = (text or "").strip()
    if not stripped:
        return None
    match = _PROPOSE_SKILL_RE.search(stripped)
    if match is None:
        return None
    instructions = match.group(1).strip().rstrip(".")
    if not instructions:
        return None
    name = _derive_skill_name(instructions)
    description = instructions
    return name, description, instructions


def _derive_skill_name(instructions: str) -> str:
    words = re.sub(r"[^\w\s]", " ", instructions).split()
    while words and words[0].lower() in {
        "write",
        "writes",
        "writing",
        "help",
        "helps",
        "that",
        "to",
        "a",
        "an",
        "the",
    }:
        words.pop(0)
    if not words:
        return "Custom Skill"
    return " ".join(words[:4]).title()


def match_skill_for_turn(user_text: str, registry: SkillRegistry) -> SkillRecord | None:
    """Match an enabled skill the user is asking to run (approved or stale on disk)."""
    playbooks = [r for r in registry.list_enabled() if r.proposed_by != "routine"]
    matched = match_enabled_skill(user_text, playbooks)
    if matched is not None:
        return matched
    lowered = (user_text or "").strip().lower()
    if not lowered:
        return None
    for rec in registry.list_all():
        if rec.status != SkillStatus.ENABLED or rec.proposed_by == "routine":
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
        use_my = _USE_MY_SKILL_RE.search(text)
        if use_my is None:
            return None

    matches: list[SkillRecord] = []
    use_my_label = None
    use_my_match = _USE_MY_SKILL_RE.search(text)
    if use_my_match:
        use_my_label = use_my_match.group(1).strip().lower()

    for rec in enabled:
        sid = rec.skill_id.lower()
        name = rec.name.strip().lower()
        if use_my_label and (use_my_label == sid or use_my_label == name or use_my_label in name):
            matches.append(rec)
            continue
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
    if not skill_turn_flags_active():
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


def _approval_prompt_from_propose_result(body: str) -> str | None:
    marker = "Tell the user: "
    idx = body.find(marker)
    if idx >= 0:
        return body[idx + len(marker) :].strip()
    if "need your approval" in body.lower():
        return body
    return None


@dataclass
class SkillTurnSetup:
    model_user_text: str | None = None
    early_reply: str | None = None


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


async def _propose_via_registry(
    registry: ToolRegistry | None,
    skill_registry: SkillRegistry,
    *,
    gate: ApprovalGate | None,
    chat_id: str,
    name: str,
    description: str,
    instructions: str,
) -> str:
    if registry is not None and registry.get("propose_skill") is not None:
        tool = registry.get("propose_skill")
        out = await tool.execute(name=name, description=description, instructions=instructions)  # type: ignore[union-attr]
        return str(getattr(out, "content", None) or out or "")
    from hearth_nb.skills.loader import ProposeSkillTool

    if gate is None:
        raise ValueError("propose_skill requires approval_gate")
    return str(
        await ProposeSkillTool(skill_registry, gate, chat_id).execute(
            name=name, description=description, instructions=instructions
        )
    )


async def _prepare_skill_propose_turn(
    user_text: str,
    *,
    registry: ToolRegistry | None,
    skill_registry: SkillRegistry,
    gate: ApprovalGate | None,
    chat_id: str,
    tracing_hook: TracingHook,
) -> SkillTurnSetup | None:
    extracted = maybe_extract_skill_proposal(user_text)
    if extracted is None:
        return None
    name, description, instructions = extracted
    try:
        body = await _propose_via_registry(
            registry,
            skill_registry,
            gate=gate,
            chat_id=chat_id,
            name=name,
            description=description,
            instructions=instructions,
        )
    except Exception:
        logger.exception("deterministic propose_skill failed")
        return None
    tracing_hook.record_deterministic_tool("propose_skill", result=body)
    prompt = _approval_prompt_from_propose_result(body)
    if prompt:
        return SkillTurnSetup(early_reply=prompt)
    return SkillTurnSetup(early_reply=body)


async def apply_skill_turn_before_agent(
    user_text: str,
    *,
    settings: HearthSettings,
    registry: ToolRegistry | None,
    skill_registry: SkillRegistry,
    tracing_hook: TracingHook,
    approval_gate: ApprovalGate | None = None,
    chat_id: str = "hearth-nb",
) -> SkillTurnSetup:
    from hearth_nb.skills.routines import Routines, routines_enabled

    if routines_enabled():
        from hearth_nb.reminders.runtime import get_reminder_turn_context

        ctx = get_reminder_turn_context()
        reply = Routines(settings.data_dir).reply(
            user_text,
            chat_id=chat_id,
            gate=approval_gate,
            message_id=ctx.source_message_id if ctx else None,
        )
        if reply is not None:
            tracing_hook.record_deterministic_tool("routine", result=reply)
            return SkillTurnSetup(early_reply=reply)
    if not skill_turn_flags_active():
        return SkillTurnSetup()

    propose_setup = await _prepare_skill_propose_turn(
        user_text,
        registry=registry,
        skill_registry=skill_registry,
        gate=approval_gate,
        chat_id=chat_id,
        tracing_hook=tracing_hook,
    )
    if propose_setup is not None:
        return propose_setup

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
    if not skill_turn_flags_active():
        return route
    skill_route = skill_route_for_message(user_text, registry)
    if skill_route is None:
        return route
    if route.tool_allowlist is not None and route.tool_allowlist == SKILL_INTENT_TOOLS:
        return route
    return skill_route