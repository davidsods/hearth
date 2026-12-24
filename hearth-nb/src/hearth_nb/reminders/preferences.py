"""Resolve saved preference references in new reminder titles."""

from __future__ import annotations

import re

from hearth_nb.document_memory import PreferenceFact
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.flags import flag_env_value
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_secrets

_PREFERENCE_ADJECTIVES = "usual|preferred|favorite|default"
_QUALIFIERS = {"my", "regular", *_PREFERENCE_ADJECTIVES.split("|")}
_REFERENCE = re.compile(
    rf"\b(?:my|the)\s+(?:{_PREFERENCE_ADJECTIVES})\b"
    r"|\b(?:the one|the kind)\s+i\b|\b(?:i|we)\s+(?:mentioned|discussed|told you about)\b",
    re.I,
)
_NOUN_START = rf"\b(?P<article>the|my|that)\s+(?:(?:{_PREFERENCE_ADJECTIVES}|regular)\s+)?"
_NOUN_END = re.compile(r"\s*[.!?]*\s*$|\s+(?:and|or)\s+(?:the|my|that)\b", re.I)
_NOUN_MODIFIER = re.compile(
    r"\s*[,;:.!?–—]|\s+-\s"
    r"|\s+(?:for|from|with|without|and|or|i|we|you|that|which)\b"
    r"|\s+[\w'’-]+\s+(?:recommended|suggested|mentioned|discussed)\b",
    re.I,
)


def reminder_preference_resolution_enabled() -> bool:
    return flag_env_value("HEARTH_NB_REMINDER_PREFERENCE_RESOLUTION_ENABLED")


def _noun_forms(noun: str) -> str:
    """Match the key's noun as written or with a regular English plural."""
    if re.search(r"[^aeiou]y$", noun):
        plural = noun[:-1] + "ies"
    elif noun.endswith(("ch", "sh", "s", "x", "z")):
        plural = noun + "es"
    else:
        plural = noun + "s"
    return rf"(?:{re.escape(noun)}|{re.escape(plural)})"


def resolve_reminder_title(
    title: str, preferences: list[PreferenceFact], *, fallback_title: str | None = None
) -> str | None:
    """Return the title to store, or None if the model should interpret the reference."""
    if fallback_title is None:
        fallback_title = title
    if not preferences:
        return fallback_title

    replacements: dict[tuple[int, int], str] = {}
    for fact in preferences:
        key_words = re.findall(r"[^\W_]+", fact.key.casefold())
        while key_words and key_words[0] in _QUALIFIERS:
            key_words.pop(0)
        is_type = bool(key_words and key_words[-1] == "type")
        if key_words and key_words[-1] in {"preference", "type"}:
            key_words.pop()
        if not key_words:
            continue

        head = _noun_forms(key_words[-1])
        noun = r"\s+".join([*(re.escape(word) for word in key_words[:-1]), rf"(?P<head>{head})"])
        for match in re.finditer(_NOUN_START + noun + r"\b", title, re.I):
            if not _NOUN_END.match(title, match.end()):
                # A qualifier can change the referent. A longer noun such as
                # "tea kettle" is outside the match for "tea".
                if _NOUN_MODIFIER.match(title, match.end()):
                    return None
                continue
            if match["article"].lower() == "that":
                return None
            value = fact.value
            if is_type and not re.search(rf"\b{head}\b", value, re.I):
                value = f"{value} {match['head']}"
            span = match.span()
            if span in replacements and replacements[span] != value:
                return None
            replacements[span] = value

    if not replacements:
        return None if _REFERENCE.search(fallback_title) else fallback_title

    unresolved = title
    next_start = len(title)
    for (start, end), value in sorted(replacements.items(), reverse=True):
        if end > next_start:
            return None
        next_start = start
        value = redact_secrets(sanitize_assistant_reply(sanitize_document_text(value))).strip()
        if not value:
            return fallback_title
        title = title[:start] + value + title[end:]
        unresolved = unresolved[:start] + " " + unresolved[end:]
    return None if _REFERENCE.search(unresolved) else redact_secrets(title)
