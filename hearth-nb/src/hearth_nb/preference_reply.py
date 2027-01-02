"""Preference reply helpers (subset ported for action_verify and eval capture)."""

from __future__ import annotations

import re

from hearth_nb.turn_policy import (
    _mask_lookup_quotes,
    user_message_is_standalone,
    user_message_preference_incomplete,
    user_message_requests_preference_save,
)

_ASK_PREFERENCE_VALUE = "What value should I save for that preference?"

# The semantic router gets the whole turn on a broad memory cue. Consent to
# persist anything still requires a request in the user's own unquoted text.
_MEMORY_VERB = r"(?:save|store|retain|record|remember|keep)"
_MEMORY_CUE = re.compile(rf"\b(?:{_MEMORY_VERB}|preferences?|forget|remind|call\s+me)\b", re.I)
_CLAUSE_BOUNDARY = re.compile(r"\s*[,;]\s*(?:(?:and|but)\s+)?|\s+(?:and|but)\s+", re.I)
_REQUEST_PREFIX = (
    r"(?:(?:also|actually|then|please|just|instead),?\s+)*"
    r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?"
    r"|i(?:'d| would) like you to\s+|i (?:want|need) you to\s+)?"
)
_MEMORY_ACTION = (
    r"remember\b(?!\s+(?:not|to|what|when|where|who|how|why|if|whether)\b)"
    r"|(?:don'?t|do not) forget\b(?!\s+(?:to|about)\b)"
    r"|(?:save|store|retain|record)\s+(?:(?:my|this|that|the)\s+)?preferences?"
    r"(?=\s*(?:[:=.!?]|$)|\s+(?:about|as|for|that)\b)"
    r"|(?:save|store|retain|record)\b.*\bin (?:your )?memory\b"
)
_MEMORY_REQUEST = re.compile(
    rf"^(?P<addressed>{_REQUEST_PREFIX})(?:{_MEMORY_ACTION}"
    r"|(?:keep\b.*\bin mind|call me)\b.*\b(?:for (?:the )?(?:future|next)|from now on)\b)",
    re.I,
)
_MEMORY_WITHDRAWAL = re.compile(
    rf"(?:^{_REQUEST_PREFIX}|\b(?:then|you)\s+)(?:(?:i\s+)?(?:don'?t|do\s+not|not|never|no\s+need\s+to"
    r"|(?:you\s+)?(?:should|must)\s+not)\s+"
    rf"(?:\w+\s+){{0,4}}{_MEMORY_VERB}\b|never\s+mind\b)",
    re.I,
)
_TURN_LOCAL_SCOPE = re.compile(r"\b(?:while you|for now|for this (?:turn|answer|reply|question))\b", re.I)
_DATED_METADATA = re.compile(r"[\w -]+:\s*\d{4}-\d{2}-\d{2}[.!]?")


def _unquoted_text(text: str) -> str:
    from hearth_nb.reply_sanitize import fold_typographic_quotes

    return _mask_lookup_quotes(fold_typographic_quotes(text))


def has_memory_cue(text: str) -> bool:
    """Decide whether to ask the router before another intent takes precedence."""
    if user_message_is_standalone(text):
        return False
    unquoted = _unquoted_text(text)
    return (
        _MEMORY_CUE.search(unquoted) is not None
        or user_message_requests_preference_save(unquoted)
        or maybe_extract_preference(unquoted) is not None
    )


def _clauses(text: str) -> list[str]:
    from hearth_nb.calendar_read import message_clauses

    return [
        clause.strip()
        for sentence in message_clauses(_unquoted_text(text))
        for clause in _CLAUSE_BOUNDARY.split(sentence)
        if clause.strip()
    ]


def has_turn_local_memory_cue(text: str) -> bool:
    """Match a memory cue and its turn-only scope in the same unquoted clause."""
    return any(_MEMORY_CUE.search(clause) and _TURN_LOCAL_SCOPE.search(clause) for clause in _clauses(text))


_FILE_PREFERENCE_OBJECT = re.compile(
    r"\bpreferences?\s+(?:file|doc|document|note|page|sheet|folder)\b",
    re.I,
)


def _matches_memory_request(clause: str, *, explicit_only: bool = False) -> bool:
    if _FILE_PREFERENCE_OBJECT.search(clause):
        return False
    match = _MEMORY_REQUEST.match(clause)
    if match and (match["addressed"] or not clause.endswith("?")):
        return True
    return not explicit_only and (
        user_message_requests_preference_save(clause)
        or maybe_extract_preference(clause) is not None
    )


def _is_memory_request(clause: str, *, explicit_only: bool = False) -> bool:
    if _TURN_LOCAL_SCOPE.search(clause):
        return False
    if _matches_memory_request(clause, explicit_only=explicit_only):
        return True
    lead_in = re.split(r":\s+", clause, maxsplit=1)
    return len(lead_in) == 2 and _matches_memory_request(lead_in[1].strip(), explicit_only=explicit_only)


def preference_save_request_clauses(text: str, *, explicit_only: bool = False) -> list[str]:
    """Return affirmative, durable memory requests after checking for withdrawal."""
    if user_message_is_standalone(text):
        return []
    clauses = _clauses(text)
    if any(_MEMORY_WITHDRAWAL.search(clause) for clause in clauses):
        return []
    return [clause for clause in clauses if _is_memory_request(clause, explicit_only=explicit_only)]


def preference_followup_clauses(text: str) -> list[str]:
    """Return the other clauses for the existing unavailable-capability checks."""
    return [
        clause for clause in _clauses(text)
        if not _is_memory_request(clause) and not _DATED_METADATA.fullmatch(clause)
    ]


# Narrow patterns aligned with hearth_daemon.session (no model call required).
_PREF_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"^\s*(?:(?:please\s+)?remember(?:\s+that)?\s+)?i\s+like\s+([\w'-]+(?:[ \t]+[\w'-]+){0,5}[ \t]+tea)\.?\s*$",
            re.IGNORECASE,
        ),
        "tea_preference",
    ),
    (
        re.compile(
            r"^\s*(?:please\s+)?remember(?:\s+that)?\s+i\s+prefer\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "preference",
    ),
    (
        re.compile(
            r"^\s*(?:please\s+)?remember(?:\s+that)?\s+my\s+(.+?)\s+is\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "keyed",
    ),
    (
        re.compile(
            r"^\s*my\s+preferred\s+name\s+is\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "preferred_name",
    ),
    (
        re.compile(
            r"^\s*my\s+(favorite\s+.+?)\s+is\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "keyed",
    ),
]


def maybe_extract_preference(text: str) -> tuple[str, str] | None:
    """Return (key, value) if the user message clearly states a durable preference."""
    if user_message_preference_incomplete(text):
        return None
    stripped = text.strip()
    for pattern, kind in _PREF_PATTERNS:
        match = pattern.match(stripped)
        if not match:
            continue
        if kind == "preference":
            value = match.group(1).strip().rstrip(".")
            if not value:
                continue
            return "preference", value
        if kind == "keyed":
            key = match.group(1).strip().lower().replace(" ", "_")
            value = match.group(2).strip().rstrip(".")
            if not value:
                continue
            return key, value
        if kind in {"preferred_name", "tea_preference"}:
            value = match.group(1).strip().rstrip(".")
            if not value:
                continue
            return kind, value
    return None


def format_preference_saved_reply(key: str, value: str) -> str:
    label = key.replace("_", " ")
    return f"Saved your preference: {label} is {value}."


def format_preference_recall_reply(key: str, value: str) -> str:
    """Deterministic answer for a stored preference (aligned with hearth_daemon)."""
    label = key.replace("_", " ")
    return f"Your {label} is {value}."


def incomplete_preference_reply() -> str:
    return _ASK_PREFERENCE_VALUE


def finalize_preference_turn_reply(
    user_text: str,
    model_reply: str,
    *,
    pattern_saved: tuple[str, str] | None,
    save_preference_succeeded: bool,
) -> str:
    """Replace model prose for remember-intent turns (poisoned history safe)."""
    if user_message_preference_incomplete(user_text):
        return _ASK_PREFERENCE_VALUE
    if pattern_saved is not None:
        return format_preference_saved_reply(*pattern_saved)
    if not user_message_requests_preference_save(user_text):
        return model_reply
    if save_preference_succeeded:
        return model_reply
    return model_reply
