"""Turn-level routing for small local models: fast replies and tool gating."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hearth_daemon import PRODUCT_NAME
from hearth_daemon.config import Settings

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


@dataclass(frozen=True)
class TurnRoute:
    """How a user turn should be executed."""

    fast_reply: str | None = None
    """When set, skip the model entirely and return this text."""
    disable_tools: bool = False
    """When True, pass tool_choice='none' to the model for this turn."""


def identity_reply(settings: Settings) -> str:
    """Text answer for who/what model questions (no tools)."""
    return (
        f"I'm {PRODUCT_NAME}, your private personal assistant on this Mac. "
        f"I run entirely on-device via Ollama model {settings.ollama_model!r} "
        f"(OpenAI-compatible API at {settings.ollama_base_url})."
    )


def route_turn(user_text: str, settings: Settings) -> TurnRoute:
    """Choose fast-path reply and/or tool gating for this inbound message."""
    stripped = user_text.strip()
    if not stripped:
        return TurnRoute()

    exact = _EXACT_REPLY.match(stripped)
    if exact:
        return TurnRoute(fast_reply=exact.group(1).strip())

    if _MODEL_IDENTITY.match(stripped):
        return TurnRoute(fast_reply=identity_reply(settings))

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