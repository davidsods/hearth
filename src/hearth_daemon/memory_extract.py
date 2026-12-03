"""Deterministic extraction of durable facts from user text."""

from __future__ import annotations

import re
from dataclasses import dataclass

from hearth_daemon.turn_policy import user_message_requests_preference_save


@dataclass(frozen=True)
class ExtractedMemory:
    memory_key: str
    value: str
    topic: str
    display: str


_EXPLICIT_REMEMBER = re.compile(
    r"^\s*(?:please\s+)?remember(?:\s+that)?\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_IM = re.compile(
    r"^\s*i(?:'m| am)\s+(?:a\s+)?(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_MY_IS = re.compile(
    r"^\s*my\s+([a-z][\w\s]{0,40}?)\s+is\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_ALLERGIC = re.compile(
    r"^\s*i(?:'m| am)\s+allergic\s+to\s+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)
_ACTUALLY = re.compile(
    r"^\s*actually\b[,:\s]+(.+?)\s*\.?\s*$",
    re.IGNORECASE,
)


def _slug(label: str) -> str:
    return label.strip().lower().replace(" ", "_").replace("-", "_")


def extract_memory_candidate(text: str) -> ExtractedMemory | None:
    """
    Return a memory candidate when the user states a durable fact in their own words.

    Returns None when nothing clear was stated or the message is an incomplete remember request.
    """
    stripped = text.strip()
    if not stripped:
        return None

    m = _ALLERGIC.match(stripped)
    if m:
        allergen = m.group(1).strip().rstrip(".")
        if allergen:
            return ExtractedMemory(
                memory_key="allergy",
                value=f"allergic to {allergen}",
                topic="health",
                display=f"allergic to {allergen}",
            )

    m = _IM.match(stripped)
    if m and not _JOKEISH_IM(m.group(1)):
        val = m.group(1).strip().rstrip(".")
        if val and len(val) < 120:
            key = _diet_or_trait_key(val)
            return ExtractedMemory(
                memory_key=key,
                value=val,
                topic=_topic_for_key(key),
                display=val,
            )

    m = _MY_IS.match(stripped)
    if m:
        label = m.group(1).strip()
        val = m.group(2).strip().rstrip(".")
        if label and val:
            key = _slug(label)
            return ExtractedMemory(
                memory_key=key,
                value=val,
                topic=_topic_for_key(key),
                display=f"{label} is {val}",
            )

    if user_message_requests_preference_save(stripped):
        em = _explicit_remember(stripped)
        if em is not None:
            return em

    return None


def extract_correction(text: str) -> ExtractedMemory | None:
    """Parse 'actually ...' corrections into a new fact."""
    m = _ACTUALLY.match(text.strip())
    if not m:
        return None
    body = m.group(1).strip().rstrip(".")
    if not body:
        return None
    # Re-use full extractor on the clause
    inner = extract_memory_candidate(body)
    if inner is not None:
        return inner
    if "moved to" in body.lower():
        city = body.split("moved to", 1)[-1].strip()
        if city:
            return ExtractedMemory(
                memory_key="location",
                value=city,
                topic="life",
                display=f"lives in {city}",
            )
    return ExtractedMemory(
        memory_key="fact",
        value=body,
        topic="general",
        display=body,
    )


def _explicit_remember(stripped: str) -> ExtractedMemory | None:
    m = _EXPLICIT_REMEMBER.match(stripped)
    if not m:
        return None
    clause = m.group(1).strip().rstrip(".")
    if not clause:
        return None
    # "my favorite color is green"
    m2 = re.match(r"my\s+(.+?)\s+is\s+(.+)", clause, re.IGNORECASE)
    if m2:
        key = _slug(m2.group(1))
        val = m2.group(2).strip()
        return ExtractedMemory(
            memory_key=key,
            value=val,
            topic=_topic_for_key(key),
            display=f"{m2.group(1)} is {val}",
        )
    m3 = re.match(r"i\s+(?:prefer|like)\s+(.+)", clause, re.IGNORECASE)
    if m3:
        val = m3.group(1).strip()
        return ExtractedMemory(
            memory_key="preference",
            value=val,
            topic="preferences",
            display=val,
        )
    return ExtractedMemory(
        memory_key="remembered",
        value=clause,
        topic="general",
        display=clause,
    )


def _diet_or_trait_key(val: str) -> str:
    lower = val.lower()
    if lower in {"vegetarian", "vegan", "pescatarian"}:
        return "diet"
    if "allergic" in lower:
        return "allergy"
    return "trait"


def _topic_for_key(key: str) -> str:
    if key in {"diet", "allergy"}:
        return "food"
    if key in {"location", "timezone", "city"}:
        return "life"
    if "sister" in key or "brother" in key or "mother" in key or "father" in key:
        return "family"
    if key == "preference" or key.endswith("_color"):
        return "preferences"
    return "general"


def _JOKEISH_IM(clause: str) -> bool:
    lower = clause.lower()
    return any(w in lower for w in ("batman", "millionaire", "kidding"))