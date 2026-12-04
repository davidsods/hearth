"""Fixed phrases that save a preference without a model tool call (HEA-119).

``parse`` (MIT) turns the common wordings into a key and a value. The same
phrases used to reach llama3.2, which answered "I'll remember" and never
called ``save_preference``. The honest-failure reply then replaced that claim
because nothing had been written.

A match is not a save. Callers persist the pair and only then confirm it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from parse import compile as parse_compile

_LEADING_PLEASE = re.compile(r"^(?:please\s+)+", re.IGNORECASE)

# kind, fixed key (empty when the phrase names the key)
_FREE = "free"
_KEYED = "keyed"
_FAVORITE = "favorite"
_NAME = "name"


@dataclass(frozen=True)
class PreferencePhrase:
    """One durable fact taken from the user's words."""

    key: str
    value: str
    kind: str


def _compiled(pattern: str):
    return parse_compile(pattern, case_sensitive=False)


_PATTERNS: list[tuple[object, str, str]] = [
    (_compiled("remember that I like {value}"), _FREE, "likes"),
    (_compiled("remember I like {value}"), _FREE, "likes"),
    (_compiled("I like {value}, remember that"), _FREE, "likes"),
    (_compiled("remember that I prefer {value}"), _FREE, "preference"),
    (_compiled("remember I prefer {value}"), _FREE, "preference"),
    (_compiled("I prefer {value}, remember that"), _FREE, "preference"),
    (_compiled("note that my favorite {key} is {value}"), _FAVORITE, ""),
    (_compiled("remember that my {key} is {value}"), _KEYED, ""),
    (_compiled("remember my {key} is {value}"), _KEYED, ""),
    (_compiled("my preferred name is {value}"), _NAME, "preferred_name"),
]


def normalize_preference_phrase(text: str) -> str:
    """Collapse whitespace and drop a leading please plus trailing punctuation."""
    cleaned = (
        (text or "")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    cleaned = " ".join(cleaned.split())
    cleaned = _LEADING_PLEASE.sub("", cleaned)
    return cleaned.rstrip(" \t.!?")


def _slug(raw: str) -> str:
    return raw.strip().lower().replace(" ", "_")


def _clean_value(raw: str) -> str:
    return " ".join(str(raw).strip().strip("\"'").split())


def match_preference_phrase(text: str) -> PreferencePhrase | None:
    """Return the preference this sentence states, or None when it is not one of the phrases."""
    normalized = normalize_preference_phrase(text)
    if not normalized:
        return None
    for parser, kind, fixed_key in _PATTERNS:
        found = parser.parse(normalized)
        if found is None:
            continue
        named = found.named
        value = _clean_value(named.get("value", ""))
        if not value:
            continue
        if kind in {_FREE, _NAME}:
            return PreferencePhrase(key=fixed_key, value=value, kind=kind)
        key = _slug(str(named.get("key", "")))
        if not key:
            continue
        if kind == _FAVORITE:
            key = key if key.startswith("favorite_") else f"favorite_{key}"
        return PreferencePhrase(key=key, value=value, kind=kind)
    return None


def preference_preempts_notebook(text: str) -> bool:
    """True when a note-shaped sentence is actually a favorite preference.

    ``note that my favorite tea is oolong`` would otherwise become a notebook
    note, and ``what do you know about me?`` only lists preferences.
    ``Note that the wifi code is in the drawer`` does not match and stays a note.
    Person lines such as ``my sister is Maya`` are ``keyed``, not favorites,
    so the notebook still records them.
    """
    hit = match_preference_phrase(text)
    return hit is not None and hit.kind == _FAVORITE
