"""Deterministic remember-preference handling before the nanobot agent runs."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.action_verify import ToolResultRecord, classify_tool_result
from hearth_nb.memory_store import PreferenceMemoryStore, preference_memory_store
from hearth_nb.preference_reply import (
    finalize_preference_turn_reply,
    incomplete_preference_reply,
    maybe_extract_preference,
)
from hearth_nb.preference_save import save_preference_tool_result
from hearth_nb.turn_policy import user_message_preference_incomplete

logger = logging.getLogger(__name__)


@dataclass
class PreferenceTurnResult:
    """When ``reply`` is set, ``app.chat`` returns without calling the model."""

    reply: str | None = None
    pattern_saved: tuple[str, str] | None = None
    tool_results: list[ToolResultRecord] | None = None
    tools_invoked: list[str] | None = None


async def _invoke_save_preference(
    registry: ToolRegistry | None,
    *,
    memory: PreferenceMemoryStore,
    key: str,
    value: str,
    user_text: str,
) -> tuple[str, ToolResultRecord]:
    if registry is not None and registry.get("save_preference") is not None:
        tool = registry.get("save_preference")
        out = await tool.execute(key=key, value=value)  # type: ignore[union-attr]
        body = str(getattr(out, "content", None) or getattr(out, "text", None) or out or "")
        outcome = "success" if body.startswith("Saved preference") else "failed"
        record = classify_tool_result(
            "save_preference", body, outcome=outcome, source="nanobot"
        )
        return body, record
    body = save_preference_tool_result(
        memory,
        key=key,
        value=value,
        source="user",
        user_turn_text=user_text,
    )
    outcome = "success" if body.startswith("Saved preference") else "failed"
    record = classify_tool_result("save_preference", body, outcome=outcome, source="pattern")
    return body, record


async def prepare_preference_turn(
    user_text: str,
    *,
    settings: object,
    registry: ToolRegistry | None,
    memory: PreferenceMemoryStore | None = None,
) -> PreferenceTurnResult | None:
    """Persist or ask for preference value deterministically; None if the model should run."""
    from hearth_nb.app import HearthSettings

    if not isinstance(settings, HearthSettings):
        return None
    store = memory or preference_memory_store(settings)

    if user_message_preference_incomplete(user_text):
        return PreferenceTurnResult(
            reply=incomplete_preference_reply(),
            tool_results=[],
            tools_invoked=[],
        )

    extracted = maybe_extract_preference(user_text)
    if extracted is None:
        return None

    key, value = extracted
    body, record = await _invoke_save_preference(
        registry, memory=store, key=key, value=value, user_text=user_text
    )
    if record.status != "ok":
        logger.warning("pattern preference save failed: %s", body)
        return None

    logger.info("Stored preference via pattern key=%s", key)
    pattern_saved = (key, value)
    reply = finalize_preference_turn_reply(
        user_text,
        "",
        pattern_saved=pattern_saved,
        save_preference_succeeded=True,
    )
    return PreferenceTurnResult(
        reply=reply,
        pattern_saved=pattern_saved,
        tool_results=[record],
        tools_invoked=["save_preference"],
    )