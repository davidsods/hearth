"""Deterministic remember-preference handling (HEA-173), gated by env flag."""

from __future__ import annotations

import contextvars
import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.action_verify import ToolResultRecord, classify_tool_result
from hearth_nb.document_memory import HearthDbStore, hearth_db_store
from hearth_nb.preference_reply import (
    finalize_preference_turn_reply,
    maybe_extract_preference,
)
from hearth_nb.reminders.runtime import get_reminder_turn_context
from hearth_nb.turn_policy import user_message_preference_incomplete

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.tracing_hook import TracingHook

logger = logging.getLogger(__name__)

HEARTH_NB_PREFERENCE_TURN_ENABLED_ENV = "HEARTH_NB_PREFERENCE_TURN_ENABLED"
_TURN_MEMORY: contextvars.ContextVar[HearthDbStore | None] = contextvars.ContextVar(
    "hearth_nb_turn_hearth_db",
    default=None,
)


def preference_turn_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_PREFERENCE_TURN_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _turn_memory() -> HearthDbStore | None:
    return _TURN_MEMORY.get()


def save_preference_tool_result(
    memory: HearthDbStore,
    *,
    key: str,
    value: str,
    source: str = "agent",
    user_turn_text: str | None = None,
) -> str:
    cleaned_key = key.strip().lower().replace(" ", "_")
    if not cleaned_key:
        return "TOOL_ERROR: preference key must not be empty. Do not claim the preference was saved."
    if not (value or "").strip():
        return (
            "TOOL_ERROR: preference value must not be empty. "
            "Do not claim the preference was saved."
        )
    if user_turn_text and user_turn_text.strip():
        val = value.strip().lower()
        low = user_turn_text.lower()
        if val not in low and val.replace(" ", "").replace("_", "") not in low.replace(" ", "").replace("_", ""):
            return (
                "TOOL_ERROR: preference value must appear in the user's message. "
                "Do not claim the preference was saved."
            )
    try:
        fact = memory.set_preference(key, value, source=source)
    except ValueError as exc:
        return f"TOOL_ERROR: {exc} Do not claim the preference was saved."
    return f"Saved preference {fact.key}={fact.value}"


class SavePreferenceTool(Tool):
    @property
    def name(self) -> str:
        return "save_preference"

    @property
    def description(self) -> str:
        return "Save a durable user preference that should survive restarts."

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {"type": "string"},
            },
            "required": ["key", "value"],
        }

    async def execute(self, key: str, value: str) -> ToolResult:
        mem = _turn_memory()
        if mem is None:
            from hearth_nb.app import load_settings

            mem = hearth_db_store(load_settings().data_dir)
        ctx = get_reminder_turn_context()
        ut = ctx.user_turn_text if ctx else ""
        body = save_preference_tool_result(
            mem, key=key, value=value, source="agent", user_turn_text=ut or None
        )
        return ToolResult(body)


@dataclass
class PreferenceTurnResult:
    pattern_saved: tuple[str, str] | None = None
    tool_results: list[ToolResultRecord] | None = None
    tools_invoked: list[str] | None = None


async def _invoke_save_preference(
    registry: ToolRegistry | None,
    *,
    memory: HearthDbStore,
    key: str,
    value: str,
    user_text: str,
) -> tuple[str, ToolResultRecord]:
    if registry is not None and registry.get("save_preference") is not None:
        tool = registry.get("save_preference")
        out = await tool.execute(key=key, value=value)  # type: ignore[union-attr]
        body = str(getattr(out, "content", None) or out or "")
        outcome = "success" if body.startswith("Saved preference") else "failed"
        return body, classify_tool_result("save_preference", body, outcome=outcome, source="nanobot")
    body = save_preference_tool_result(memory, key=key, value=value, source="user", user_turn_text=user_text)
    outcome = "success" if body.startswith("Saved preference") else "failed"
    return body, classify_tool_result("save_preference", body, outcome=outcome, source="pattern")


async def prepare_preference_turn(
    user_text: str,
    *,
    settings: HearthSettings,
    registry: ToolRegistry | None,
    memory: HearthDbStore,
) -> PreferenceTurnResult | None:
    if not preference_turn_enabled():
        return None
    if user_message_preference_incomplete(user_text):
        return PreferenceTurnResult(tool_results=[], tools_invoked=[])
    extracted = maybe_extract_preference(user_text)
    if extracted is None:
        return None
    key, value = extracted
    body, record = await _invoke_save_preference(registry, memory=memory, key=key, value=value, user_text=user_text)
    if record.status != "ok":
        logger.warning("pattern preference save failed: %s", body)
        return None
    logger.info("Stored preference via pattern key=%s", key)
    return PreferenceTurnResult(
        pattern_saved=(key, value),
        tool_results=[record],
        tools_invoked=["save_preference"],
    )


async def apply_preference_turn_before_agent(
    user_text: str,
    *,
    settings: HearthSettings,
    registry: ToolRegistry | None,
    state: TurnIntegrityState,
    tracing_hook: TracingHook,
) -> contextvars.Token[HearthDbStore | None] | None:
    if not preference_turn_enabled():
        return None
    store = hearth_db_store(settings.data_dir)
    state.memory = store
    token = _TURN_MEMORY.set(store)
    pref = await prepare_preference_turn(user_text, settings=settings, registry=registry, memory=store)
    if pref is None:
        return token
    if pref.tool_results:
        state.tool_results.extend(pref.tool_results)
    state.pattern_saved = pref.pattern_saved
    for name in pref.tools_invoked or []:
        content = next((r.content for r in (pref.tool_results or []) if r.name == name), "")
        tracing_hook.record_deterministic_tool(name, result=content)
    return token


def bind_preference_turn_memory(store: HearthDbStore) -> contextvars.Token[HearthDbStore | None]:
    return _TURN_MEMORY.set(store)


def reset_preference_turn_memory(token: contextvars.Token[HearthDbStore | None] | None) -> None:
    if token is not None:
        _TURN_MEMORY.reset(token)


def finalize_preference_turn_reply_if_enabled(
    user_text: str,
    reply: str,
    *,
    tool_results: Any,
    pattern_saved: tuple[str, str] | None,
) -> str:
    if not preference_turn_enabled():
        return reply
    save_ok = any(
        rec.name == "save_preference" and rec.status == "ok" for rec in tool_results
    )
    return finalize_preference_turn_reply(
        user_text,
        reply,
        pattern_saved=pattern_saved,
        save_preference_succeeded=save_ok,
    )


def preference_tools() -> list[Tool]:
    if not preference_turn_enabled():
        return []
    return [SavePreferenceTool()]