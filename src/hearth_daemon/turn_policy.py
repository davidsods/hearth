"""Turn-level tool gating for small local models (model always runs)."""

from __future__ import annotations

import re
from dataclasses import dataclass
_EXACT_REPLY = re.compile(
    r"^\s*reply\s+with\s+exactly\s*:\s*(.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_MODEL_IDENTITY = re.compile(
    r"^\s*(?:"
    r"(?:what|which)\s+model(?:\s+are\s+you(?:\s+running)?)?"
    r"|who\s+are\s+you"
    r"|what\s+are\s+you(?:\s+running\s+on)?"
    r")\s*\??\s*$",
    re.IGNORECASE,
)
_GREETING_ONLY = re.compile(
    r"^\s*(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|thanks|thank\s+you)[!.?\s]*$",
    re.IGNORECASE,
)

# User must explicitly ask for web lookup — not for identity, exact text, or chit-chat.
_WEB_RESEARCH_CUES = (
    "look up",
    "look on the web",
    "search the web",
    "search online",
    "on the web",
    "on the internet",
    "google ",
    "fetch ",
    "http://",
    "https://",
    "web page",
    "website",
    "browse ",
    "open url",
)


RESEARCH_WEB_PAGE_DENIED = (
    "TOOL_ERROR: research_web_page is only for explicit web lookup requests. "
    "Answer from your Runtime/identity instructions or ask the user to clarify."
)


@dataclass(frozen=True)
class TurnRoute:
    """Per-turn model settings (Ollama always runs)."""

    disable_tools: bool = False
    """When True, pass tool_choice='none' to the model for this turn."""


def research_web_page_denied(user_turn_text: str) -> str | None:
    """Return the TOOL_ERROR body when web fetch is not allowed for this user message."""
    if user_turn_text.strip() and not user_message_requests_web_research(user_turn_text):
        return RESEARCH_WEB_PAGE_DENIED
    return None


def route_turn(user_text: str) -> TurnRoute:
    """Choose tool gating for this inbound message (never skips the model)."""
    stripped = user_text.strip()
    if not stripped:
        return TurnRoute()

    if _EXACT_REPLY.match(stripped) or _MODEL_IDENTITY.match(stripped):
        return TurnRoute(disable_tools=True)

    if _GREETING_ONLY.match(stripped):
        return TurnRoute(
            disable_tools=True,
        )

    if not user_message_requests_web_research(stripped):
        # Small models still get tools for file search / mail when relevant, but web
        # fetch is gated in research_web_page; disable tools for very short non-action text.
        if len(stripped) < 80 and "?" not in stripped and not _looks_like_tool_request(stripped):
            return TurnRoute(disable_tools=True)

    return TurnRoute()


def user_message_requests_web_research(text: str) -> bool:
    """True when the user clearly asked to fetch or search the web."""
    lowered = text.lower()
    if "google.com" in lowered or "www." in lowered:
        return True
    return any(cue in lowered for cue in _WEB_RESEARCH_CUES)


def _looks_like_tool_request(text: str) -> bool:
    lowered = text.lower()
    clues = (
        "search my ",
        "find file",
        "search email",
        "calendar",
        "reminder",
        "send ",
        "remember",
        "save ",
        "skill",
    )
    return any(c in lowered for c in clues)