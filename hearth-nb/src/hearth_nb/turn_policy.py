"""Turn-level phrase guards (subset ported for action_verify / HEA-114)."""

from __future__ import annotations

import re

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
    "check the web",
    "on the web for",
    "google ",
    "fetch ",
    "http://",
    "https://",
    "web page",
    "website",
    "browse ",
    "open url",
)

_IMPLICIT_WEB_SEARCH_VERB = re.compile(
    r"\b(?:"
    r"search\s+for"
    r"|google"
    r"|look\s+(?:for|into)"
    r"|find\s+out"
    r"|find\s+(?:me\s+)?(?:the|a|an|some|any|info|information|details|news|latest|current"
    r"|today'?s|tonight'?s|yesterday'?s|who|what|when|where|how|which|reviews?|prices?)\b"
    r"|check\s+(?:the\s+)?(?:news|score|scores|weather|forecast|price|prices|headlines)"
    r")",
    re.IGNORECASE,
)

_IMPLICIT_WEB_FRESHNESS = re.compile(
    r"\b(?:"
    r"latest|news|headlines?|breaking"
    r"|scores?|standings|box\s+score|who\s+won|won\s+(?:the|last)"
    r"|weather|forecast"
    r"|stock\s+price|share\s+price|price\s+of|exchange\s+rate|bitcoin\s+price"
    r"|trending|release\s+date|box\s+office|election\s+results?"
    r"|current\s+(?:events|price|status|ceo|president|prime\s+minister)"
    r")\b",
    re.IGNORECASE,
)

_LOCAL_TARGET = re.compile(r"\b(?:files?|folders?|documents?|spotlight|my\s+mac)\b", re.IGNORECASE)

_IN_CHAT_REPLY_PREFIXES = (
    "reply with",
    "reply exactly",
    "respond with",
    "say",
)


def user_message_requests_preference_save(text: str) -> bool:
    lowered = text.lower()
    return any(cue in lowered for cue in _PREFERENCE_SAVE_CUES)


def user_message_is_exact_reply_instruction(text: str) -> bool:
    return bool(_EXACT_REPLY.match(text.strip()))


def user_message_is_in_chat_reply_instruction(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if _EXACT_REPLY.match(stripped):
        return True
    low = stripped.lower()
    return any(low.startswith(prefix) for prefix in _IN_CHAT_REPLY_PREFIXES)


def user_message_requests_web_research(text: str) -> bool:
    lowered = text.lower()
    if "google.com" in lowered or "www." in lowered:
        return True
    if any(cue in lowered for cue in _WEB_RESEARCH_CUES):
        return True
    return user_message_implies_web_research(text)


def user_message_implies_web_research(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if _EXACT_REPLY.match(stripped) or _MODEL_IDENTITY.match(stripped):
        return False
    if _looks_like_file_request(stripped) or _LOCAL_TARGET.search(stripped):
        return False
    if user_message_requests_stub_capability(stripped):
        return False
    if user_message_requests_preference_save(stripped):
        return False
    return bool(
        _IMPLICIT_WEB_SEARCH_VERB.search(stripped) or _IMPLICIT_WEB_FRESHNESS.search(stripped)
    )


def user_message_requests_stub_capability(text: str) -> bool:
    lowered = text.lower()
    if re.search(
        r"what(?:'s|s| is)\s+on\s+(?:my\s+)?(?:calendar\s+)?tomorrow",
        lowered,
    ):
        return True
    if re.search(r"what(?:'s|s| is)\s+on\s+(?:my\s+)?calendar", lowered):
        return True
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
    return (
        _looks_like_file_request(text)
        or _looks_like_preference_list_request(text)
        or _looks_like_skill_request(text)
    )


def _looks_like_preference_list_request(text: str) -> bool:
    lowered = text.lower()
    clues = (
        "saved preferences",
        "my preferences",
        "preferences do you have",
        "preferences have you saved",
    )
    return any(c in lowered for c in clues)


def _looks_like_file_request(text: str) -> bool:
    lowered = text.lower()
    clues = (
        "find file",
        "find my file",
        "find my ",
        "search my files",
        "search my local files",
        "local file",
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