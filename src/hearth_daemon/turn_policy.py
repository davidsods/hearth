"""Turn-level tool gating for small local models (model always runs)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from hearth_daemon.tool_prepare import ToolProfile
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
_PREFERENCE_SAVE_CUES = (
    "remember",
    "don't forget",
    "dont forget",
    "do not forget",
    "my preference",
    "save preference",
    "i prefer",
    "call me ",
    "preferred name",
)

_WEB_RESEARCH_CUES = (
    "look up",
    "look on the web",
    "search the web",
    "search online",
    "use the web",
    "using the web",
    "from the web",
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

    tool_profile: ToolProfile = "all"
    """Which function tools may be advertised to the model this turn."""

    omit_model_history: bool = False
    """When True, prior thread rows are not replayed (exact/identity/greeting/factual)."""

    @property
    def disable_tools(self) -> bool:
        """Legacy flag: no tools on the wire for this turn."""
        return self.tool_profile == "none"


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
        return TurnRoute(tool_profile="none", omit_model_history=True)

    if _GREETING_ONLY.match(stripped):
        return TurnRoute(tool_profile="none", omit_model_history=True)

    if user_message_preference_incomplete(stripped):
        return TurnRoute(tool_profile="no_web", omit_model_history=False)

    if user_message_requests_stub_capability(stripped):
        return TurnRoute(tool_profile="none", omit_model_history=False)

    if user_message_requests_web_research(stripped):
        return TurnRoute(tool_profile="all")

    if user_message_requests_preference_save(stripped):
        return TurnRoute(tool_profile="no_web")

    if user_message_needs_mac_tools(stripped):
        return TurnRoute(tool_profile="no_web")

    # Plain factual / chit-chat: model only, no tools (avoids mistaken file-search calls).
    return TurnRoute(tool_profile="none", omit_model_history=True)


def user_message_requests_preference_save(text: str) -> bool:
    """True when the user asked to remember or set a durable preference."""
    lowered = text.lower()
    return any(cue in lowered for cue in _PREFERENCE_SAVE_CUES)


def user_message_preference_incomplete(text: str) -> bool:
    """True when a remember request is missing the value (e.g. ends with 'favorite_color is')."""
    if not user_message_requests_preference_save(text):
        return False
    stripped = text.strip()
    if re.search(r"(?:^|:)\s*[a-z0-9_ ]+\s+is\s*\.?\s*$", stripped, re.IGNORECASE):
        return True
    if re.search(r"\bremember\b.*\bis\s*\.?\s*$", stripped, re.IGNORECASE):
        return True
    return False


def user_message_is_exact_reply_instruction(text: str) -> bool:
    """True when the user message is a strict exact-reply instruction."""
    return bool(_EXACT_REPLY.match(text.strip()))


def user_message_requests_web_research(text: str) -> bool:
    """True when the user clearly asked to fetch or search the web."""
    lowered = text.lower()
    if "google.com" in lowered or "www." in lowered:
        return True
    return any(cue in lowered for cue in _WEB_RESEARCH_CUES)


def user_message_requests_stub_capability(text: str) -> bool:
    """Mail/Calendar/Reminders/outbound email are stub-only until Mac bridges land."""
    lowered = text.lower()
    cues = (
        "calendar",
        "reminder",
        "remind me",
        "my inbox",
        "search email",
        "search my email",
        "email ",
        "e-mail",
        "send an email",
        "send email",
        "mail ",
    )
    if any(cue in lowered for cue in cues):
        return True
    if lowered.startswith("email "):
        return True
    return False


def user_message_needs_mac_tools(text: str) -> bool:
    """True when the user asked for file search or skill registry actions."""
    return _looks_like_file_request(text) or _looks_like_skill_request(text)


def _looks_like_file_request(text: str) -> bool:
    lowered = text.lower()
    clues = (
        "find file",
        "find my file",
        "find my ",
        "search my files",
        "search for file",
        "search files",
        "file named",
        "filename",
        "folder",
        "document",
        "spreadsheet",
        "on my mac",
        "on disk",
        "locate ",
        "where is my",
        "downloads folder",
        "desktop",
        ".pdf",
        ".doc",
        ".xlsx",
        ".csv",
    )
    return any(c in lowered for c in clues)


def _looks_like_skill_request(text: str) -> bool:
    lowered = text.lower()
    clues = (
        "enable skill",
        "propose skill",
        "invoke skill",
        "list skills",
        "run skill",
    )
    return any(c in lowered for c in clues)