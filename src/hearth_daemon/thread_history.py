"""Thread history sent to the local model: caps and poison filtering."""

from __future__ import annotations

import re

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart

from hearth_daemon.memory import ThreadMessage
from hearth_daemon.tool_prepare import ToolProfile

# Default short-term window for small models (user + assistant turns).
DEFAULT_THREAD_HISTORY_LIMIT = 12

_TOOL_ERROR_MARKER = re.compile(r"\bTOOL_ERROR\b", re.IGNORECASE)
_RESEARCH_WEB_TOOL_NARRation = re.compile(
    r"research_web_page|web\s+scraper|explicit web lookup",
    re.IGNORECASE,
)


def is_poisoned_assistant_turn(content: str) -> bool:
    """True when a stored assistant message should not be replayed to the model."""
    stripped = content.strip()
    if not stripped:
        return True
    if _TOOL_ERROR_MARKER.search(stripped):
        return True
    if _RESEARCH_WEB_TOOL_NARRation.search(stripped) and any(
        phrase in stripped.lower()
        for phrase in (
            "tool can only be used",
            "do not claim",
            "tool_error",
            "ask the user to clarify",
        )
    ):
        return True
    return False


def thread_to_model_messages(messages: list[ThreadMessage]) -> list[ModelMessage]:
    """Convert stored thread turns into PydanticAI message history."""
    history: list[ModelMessage] = []
    for msg in messages:
        if msg.role == "user":
            history.append(ModelRequest(parts=[UserPromptPart(content=msg.content)]))
        elif msg.role == "assistant":
            history.append(ModelResponse(parts=[TextPart(content=msg.content)]))
    return history


def filter_thread_messages_for_model(
    messages: list[ThreadMessage],
    *,
    limit: int = DEFAULT_THREAD_HISTORY_LIMIT,
) -> list[ThreadMessage]:
    """Return recent non-poison turns (chronological), capped."""
    if limit < 1:
        return []
    recent = messages[-limit:] if len(messages) > limit else list(messages)
    kept: list[ThreadMessage] = []
    for msg in recent:
        if msg.role == "assistant" and is_poisoned_assistant_turn(msg.content):
            continue
        kept.append(msg)
    return kept


def build_model_message_history(
    prior: list[ThreadMessage],
    *,
    tool_profile: ToolProfile,
    omit_history: bool = False,
    limit: int = DEFAULT_THREAD_HISTORY_LIMIT,
) -> list[ModelMessage]:
    """History for pydantic-ai; omit only when the turn route says so."""
    _ = tool_profile  # kept for call-site symmetry with tool gating
    if omit_history:
        return []
    filtered = filter_thread_messages_for_model(prior, limit=limit)
    return thread_to_model_messages(filtered)


def model_history_char_count(history: list[ModelMessage]) -> int:
    """Approximate history size for observability (no content logged)."""
    total = 0
    for msg in history:
        parts = getattr(msg, "parts", []) or []
        for part in parts:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                total += len(content)
    return total