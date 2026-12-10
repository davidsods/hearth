"""Restore the route that qualifies a travel time quoted from a document (HEA-253)."""

from __future__ import annotations

import re

_TRAVEL_TIME_QUESTION = re.compile(
    r"\bhow long\b.{0,80}?\b(?:drive|driving|ride|trip|journey|get)\b"
    r"|\b(?:drive|driving|travel) time\b",
    re.IGNORECASE | re.DOTALL,
)
_DURATION = re.compile(
    r"\b(?:\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
    r"\s+(?:hours?|minutes?)\b",
    re.IGNORECASE,
)
# Numbered roads only: nothing else from the untrusted file is copied into the reply.
_ROUTE = re.compile(
    r"\b(?:(?:(?:state|county|us)\s+)?(?:highway|hwy|route|road|interstate)\s+\d{1,4}"
    r"|I-\d{1,3})\b",
    re.IGNORECASE,
)
_NEGATED = re.compile(r"\b(?:not|never|avoid|closed|instead|don't|do not)\b", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n\s*\n")
_NO_BREAK_SPACES = str.maketrans({" ": " ", " ": " ", " ": " "})


def _flat(text: str) -> str:
    return " ".join(text.split()).lower()


def restore_travel_route(reply: str, *, user_text: str, excerpt: str) -> str:
    """Name the file's route when the reply repeats its travel time without one.

    Acts only when exactly one numbered road shares a sentence with that time.
    Travel-time replies also get plain spaces so "highway 120" reads literally.
    """
    if not _TRAVEL_TIME_QUESTION.search(user_text or ""):
        return reply
    reply = reply.translate(_NO_BREAK_SPACES)
    if _ROUTE.search(reply):
        return reply
    quoted = {_flat(m) for m in _DURATION.findall(reply)}
    if len(quoted) != 1:
        return reply
    routes: dict[str, str] = {}
    for sentence in _SENTENCE_END.split(excerpt.translate(_NO_BREAK_SPACES)):
        times = {_flat(m) for m in _DURATION.findall(sentence)}
        if not times & quoted:
            continue
        found = {_flat(m): " ".join(m.split()) for m in _ROUTE.findall(sentence)}
        # Several times, several roads or a negation make the pairing a guess.
        if len(times) != 1 or len(found) > 1 or _NEGATED.search(sentence):
            return reply
        routes.update(found)
    if len(routes) != 1:
        return reply
    route = next(iter(routes.values()))
    return f"{reply.rstrip()}\n\nThe file gives that time for the route via {route}."
