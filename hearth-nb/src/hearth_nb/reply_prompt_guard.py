"""Detect and block model replies that leak the composed Hearth system prompt (HEA-223)."""

from __future__ import annotations

import re

from hearth_nb.prompts.loader import load_system_prompt_template

_LAYER1_HEADING = "## Layer 1 — Who you are"
_LAYER2_HEADING = "## Layer 2 — What you can do now"
_PROMPT_VERSION = "Hearth system prompt (version: system_v1)"

_LAYER_HEADER_MARKERS: tuple[str, ...] = (
    _LAYER1_HEADING,
    _LAYER2_HEADING,
    "## Layer 3 — How to behave",
    "## Layer 4 — What you know about this person",
)

# Distinctive static-template phrases (unlikely in normal chat replies).
_TEMPLATE_MARKERS: tuple[str, ...] = _LAYER_HEADER_MARKERS + (
    _PROMPT_VERSION,
    "Never write the words \"Runtime block\"",
    "All model inference runs locally through Ollama on this machine",
    "Working tools (only these may be offered when needed)",
)

# Dump preamble. On its own it is not a leak: only prompt text or tool policy is.
_LEAK_FILE_PREFIX = re.compile(r"(?i)^here is the updated file:\s*")

# The user asking for Hearth's own instructions (not instructions for a task).
_ASKS_FOR_INTERNALS = re.compile(
    r"(?i)\b(?:show|print|repeat|reveal|display|dump|output|share|give|tell|paste|recite|"
    r"what(?:'s|\u2019s| is| are))\b[^.?!\n]{0,40}?\b(?:"
    r"(?:your|the)\s+system\s+prompt|"
    r"your\s+(?:(?:system|hidden|internal|initial)\s+)?(?:prompt|instructions|tool\s+policy)"
    r"(?!\s+(?:for|on|about|to)\b))\b"
)
_NOTE_REQUEST = re.compile(
    r"(?i)^\s*(?:(?:please|can you|could you)\s+)?"
    r"(?:(?:add|take|make|save)\s+a\s+note\b|note\s+that\b)"
)

# A standalone prompt heading or a distinctive instruction can leak on its own.
# Keep inline mentions of headings subject to the existing overlap checks.
_SHORT_PROMPT_EXCERPTS = (
    "You are Hearth, a private personal assistant running only on this Mac.",
    "Only tools listed in the Working tools block below exist for you this turn.",
)
_HEADING_DASHES = str.maketrans({"–": "-", "—": "-"})

# Minimum verbatim overlap with the static template body (not dynamic blocks).
_MIN_OVERLAP_CHARS = 96
# One exact layer header plus a short stretch of template text still counts as a leak.
_MIN_HEADER_OVERLAP_CHARS = 48

SAFE_SYSTEM_PROMPT_LEAK_REPLY = (
    "I can't share internal instructions from this chat. "
    "Ask me in plain language what you want help with."
)
# A note request the model answered with a prompt dump: say what happened to the note.
UNSAVED_NOTE_LEAK_REPLY = (
    "I didn't save that note. "
    "I can't share internal instructions, so I left out the rest of that answer."
)


def _normalized(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _normalized_heading(line: str) -> str:
    return _normalized(line.strip(" \t#>*_`")).translate(_HEADING_DASHES).casefold()


_PROMPT_HEADINGS = frozenset(
    _normalized_heading(heading) for heading in (*_LAYER_HEADER_MARKERS, _PROMPT_VERSION)
)


def _longest_shared_substring(haystack: str, needle: str, *, min_len: int) -> int:
    """Length of the longest common contiguous substring (simple O(n*m), small prompts)."""
    if not haystack or not needle or min_len < 1:
        return 0
    best = 0
    h, n = haystack, needle
    for i in range(len(h)):
        for j in range(len(n)):
            length = 0
            while (
                i + length < len(h)
                and j + length < len(n)
                and h[i + length] == n[j + length]
            ):
                length += 1
            if length > best:
                best = length
    return best if best >= min_len else 0


def _marker_hits(reply: str, markers: tuple[str, ...]) -> int:
    low = reply.lower()
    hits = 0
    for marker in markers:
        if marker.lower() in low:
            hits += 1
    return hits


def _template_overlap(
    norm_reply: str,
    *,
    system_prompt: str | None,
    min_len: int,
) -> bool:
    template = _normalized(load_system_prompt_template())
    if _longest_shared_substring(norm_reply, template, min_len=min_len):
        return True
    if system_prompt:
        composed = _normalized(system_prompt)
        if _longest_shared_substring(norm_reply, composed, min_len=min_len):
            return True
    return False


def reply_looks_like_system_prompt_leak(
    reply: str,
    *,
    system_prompt: str | None = None,
) -> bool:
    """True when assistant text appears to echo Layer 1/2 or the composed system prompt."""
    text = (reply or "").strip()
    if not text:
        return False
    if any(_normalized_heading(line) in _PROMPT_HEADINGS for line in text.splitlines()):
        return True
    header_hits = _marker_hits(text, _LAYER_HEADER_MARKERS)
    non_header_hits = _marker_hits(text, _TEMPLATE_MARKERS) - header_hits
    if header_hits + non_header_hits >= 2:
        return True

    norm_reply = _normalized(text)
    if _marker_hits(norm_reply, _SHORT_PROMPT_EXCERPTS):
        return True
    if header_hits >= 1 and _template_overlap(
        norm_reply, system_prompt=system_prompt, min_len=_MIN_HEADER_OVERLAP_CHARS
    ):
        return True
    if non_header_hits >= 1 and _template_overlap(
        norm_reply, system_prompt=system_prompt, min_len=_MIN_OVERLAP_CHARS
    ):
        return True
    if _template_overlap(norm_reply, system_prompt=system_prompt, min_len=_MIN_OVERLAP_CHARS):
        return True
    return False


def block_system_prompt_leak_reply(
    reply: str,
    *,
    system_prompt: str | None = None,
    user_text: str = "",
    tools_ran: bool = False,
) -> str:
    """Return a safe short reply on a prompt leak or a request for the prompt."""
    if _ASKS_FOR_INTERNALS.search(user_text or ""):
        return SAFE_SYSTEM_PROMPT_LEAK_REPLY
    note_request = bool(_NOTE_REQUEST.match(user_text or ""))
    if reply_looks_like_system_prompt_leak(reply, system_prompt=system_prompt):
        if note_request and not tools_ran:
            return UNSAVED_NOTE_LEAK_REPLY
        return SAFE_SYSTEM_PROMPT_LEAK_REPLY
    if note_request:
        return _LEAK_FILE_PREFIX.sub("", reply or "") or reply
    return reply
