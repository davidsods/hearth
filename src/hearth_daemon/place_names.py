"""Place-name handling for web search (HEA-82 / HEA-83).

"weather in SF tomorrow" used to be searched verbatim as ``weather SF tomorrow`` and engines
returned another city (Fort Mohave, AZ). This module:

* expands common city abbreviations to an unambiguous "City, ST" form before searching, and
* extracts the place a user asked about so excerpts that never mention it can be rejected.

Build-vs-buy: Litecoder (MIT) ships no gazetteer data in its sdist (it needs a Who's On First
download plus heavy deps), and geonamescache (MIT) is a ~35 MB wheel whose alias data has no
"SF"/"DC"-style abbreviations, so neither fits a bundled offline daemon. A small stdlib alias
table covers the abbreviations people actually type; unknown places are passed through.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# abbreviation -> canonical "City, ST" (US state disambiguates e.g. "Washington").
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

# Cities that are often typed in full; used so "San Francisco" is still checked in excerpts.
_KNOWN_FULL = tuple(sorted({v.split(",")[0].lower() for v in _ALIASES.values()}))

_STATE_CODES = frozenset(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV "
    "NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split()
)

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
_MONTHS = frozenset(
    "january february march april may june july august september october november december".split()
)
_PHRASE_PREP = re.compile(r"\b(?:in|for|near|around|at)\s+(?P<rest>[^?.!,;]+)", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z][A-Za-z.'-]*")


@dataclass(frozen=True)
class Place:
    """A place the user asked about and the lowercase terms an excerpt may use for it."""

    display: str
    terms: tuple[str, ...]


def _canonical_present(text: str, canonical: str) -> bool:
    city = canonical.split(",")[0].lower()
    return city in text.lower()


def _alias_allowed(text: str, match: re.Match[str]) -> bool:
    before = text[: match.start()]
    if before.rstrip().endswith(","):
        return False  # "Washington, DC" / "Austin, TX": already a state code
    if _PLACE_INTENT.search(text):
        return True
    return bool(_PREPOSITION_BEFORE.search(before))


def expand_place_abbreviations(text: str) -> str:
    """Expand city abbreviations ("weather SF tomorrow" -> "weather San Francisco, CA tomorrow").

    Only fires on place-like contexts (weather/forecast intent or "in/for/near <abbr>") so
    "DC Comics" or "LA Lakers" are left alone, and never when the full city is already there.
    """

    def repl(match: re.Match[str]) -> str:
        canonical = _ALIASES[match.group(1).lower()]
        if _canonical_present(text, canonical) or not _alias_allowed(text, match):
            return match.group(0)
        return canonical

    return _ALIAS_RE.sub(repl, text)


def _terms_for(phrase: str) -> tuple[str, ...]:
    words = [w for w in re.split(r"[\s,]+", phrase.strip()) if w]
    while len(words) > 1 and words[-1].upper() in _STATE_CODES and words[-1].isupper():
        words.pop()
    city = " ".join(words).lower().strip(".'")
    return (city,) if city else ()


def places_in_text(text: str) -> list[Place]:
    """Places the user named: known cities/abbreviations, plus the phrase after "in" for weather."""
    found: dict[str, Place] = {}
    expanded = expand_place_abbreviations(text or "")
    lowered = expanded.lower()
    for city in _KNOWN_FULL:
        if re.search(rf"(?<!\w){re.escape(city)}(?!\w)", lowered):
            found.setdefault(city, Place(city.title(), (city,)))
    if _PLACE_INTENT.search(text or ""):
        for m in _PHRASE_PREP.finditer(expanded):
            words: list[str] = []
            for w in _WORD.findall(m.group("rest")):
                lw = w.lower().strip(".'")
                if lw in _TIME_STOP or lw in _MONTHS:
                    break
                words.append(w)
            if not words or len(words) > 4:
                continue
            phrase = " ".join(words)
            terms = _terms_for(phrase)
            if terms and terms[0] not in found and len(terms[0]) >= 3:
                found.setdefault(terms[0], Place(phrase, terms))
    return list(found.values())


def mentions_place(url: str, body: str, places: list[Place]) -> bool:
    """True when the URL or excerpt names at least one of the asked places (all if none asked)."""
    if not places:
        return True
    hay = f"{url} {body}".lower()
    hay_spaced = re.sub(r"[-_/+]", " ", hay)  # URL slugs: /weather/san-francisco-ca
    for place in places:
        for term in place.terms:
            if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", hay_spaced):
                return True
    return False


def filter_excerpts_by_place(
    excerpts: list[tuple[str, str]], places: list[Place]
) -> list[tuple[str, str]]:
    """Drop excerpts that never mention the asked place (e.g. a Fort Mohave page for SF)."""
    if not places:
        return excerpts
    return [(u, t) for u, t in excerpts if mentions_place(u, t, places)]
