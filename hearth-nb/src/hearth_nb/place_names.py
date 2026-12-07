"""City alias expansion for weather geocoding (ported from hearth_daemon.place_names, HEA-82/209)."""

from __future__ import annotations

import re

_ALIASES: dict[str, str] = {
    "sf": "San Francisco, CA",
    "sfo": "San Francisco, CA",
    "nyc": "New York, NY",
    "la": "Los Angeles, CA",
    "dc": "Washington, DC",
    "phx": "Phoenix, AZ",
    "chi": "Chicago, IL",
    "atl": "Atlanta, GA",
    "bos": "Boston, MA",
    "pdx": "Portland, OR",
    "lv": "Las Vegas, NV",
    "slc": "Salt Lake City, UT",
    "stl": "St. Louis, MO",
    "kc": "Kansas City, MO",
    "abq": "Albuquerque, NM",
    "dfw": "Dallas, TX",
    "msp": "Minneapolis, MN",
    "mpls": "Minneapolis, MN",
    "nola": "New Orleans, LA",
    "philly": "Philadelphia, PA",
    "vegas": "Las Vegas, NV",
    "indy": "Indianapolis, IN",
}

_PLACE_INTENT = re.compile(
    r"\b(?:weather|forecast|temperature|temp|rain|snow|humidity|time\s+in)\b", re.IGNORECASE
)
_PREPOSITION_BEFORE = re.compile(r"\b(?:in|for|near|at|around|of|from|to)\s+$", re.IGNORECASE)
_ALIAS_RE = re.compile(
    r"(?<![\w@.])(" + "|".join(sorted(map(re.escape, _ALIASES), key=len, reverse=True)) + r")(?![\w@])",
    re.IGNORECASE,
)
_TIME_STOP = frozenset(
    "today tomorrow tonight now currently later this next on at right tmrw tmw yesterday "
    "monday tuesday wednesday thursday friday saturday sunday morning afternoon evening "
    "weekend week please and or with is will be the".split()
)
_PHRASE_PREP = re.compile(r"\b(?:in|for|near|around|at)\s+(?P<rest>[^?.!,;]+)", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z][A-Za-z.'-]*")


def _canonical_present(text: str, canonical: str) -> bool:
    return canonical.split(",")[0].lower() in text.lower()


def _alias_allowed(text: str, match: re.Match[str]) -> bool:
    before = text[: match.start()]
    if before.rstrip().endswith(","):
        return False
    if _PLACE_INTENT.search(text):
        return True
    return bool(_PREPOSITION_BEFORE.search(before))


def expand_place_abbreviations(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        canonical = _ALIASES[match.group(1).lower()]
        if _canonical_present(text, canonical) or not _alias_allowed(text, match):
            return match.group(0)
        return canonical

    return _ALIAS_RE.sub(repl, text or "")


def primary_place_label(text: str) -> str | None:
    expanded = expand_place_abbreviations(text)
    lowered = expanded.lower()
    for canonical in sorted(set(_ALIASES.values()), key=len, reverse=True):
        if canonical.lower() in lowered:
            return canonical
    if not _PLACE_INTENT.search(text or ""):
        return None
    for m in _PHRASE_PREP.finditer(expanded):
        words: list[str] = []
        for w in _WORD.findall(m.group("rest")):
            lw = w.lower().strip(".'")
            if lw in _TIME_STOP:
                break
            words.append(w)
        if words:
            return " ".join(words)
    return None