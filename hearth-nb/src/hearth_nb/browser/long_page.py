"""Show the parts of a long page that match the request, as whole lines in page order (HEA-421)."""

from __future__ import annotations

import re

from hearth_nb.documents.retrieve import bm25_top_segment_indices

MAX_FULL_TEXT_CHARS = 200_000
_BLOCK_CHARS = 400
_GAP = "[… part of the page is left out here …]"
_NOTE = "[This page is long. These are the parts that best match the request, not the whole page.]"
_URL = re.compile(r"\bhttps?://\S+", re.IGNORECASE)
# Words about using the browser. They would match menus and help text instead of the answer.
_COMMAND = re.compile(
    r"\b(?:please|use|using|your|the|my|browser|open|visit|go|to|and|then|tell|me|find|show|read|page|website|site|"
    r"check|look|for|on|in|at|of|a|an|is|are|do|does|i|it)\b", re.IGNORECASE,
)

_NUMBER = re.compile(r"\b\w*\d\w*\b")
_RARE_BLOCKS = 3


def _with_rare_number(query: str, blocks: list[str]) -> list[int]:
    """Blocks holding a number or code from the request that few others hold, such as a room number.

    The shared ranking only counts words of three letters or more.
    """
    found: list[int] = []
    for number in dict.fromkeys(_NUMBER.findall(query.lower())):
        held = [i for i, block in enumerate(blocks) if number in _NUMBER.findall(block.lower())]
        found += held if len(held) <= _RARE_BLOCKS else []
    return found


def request_topic(request: str) -> str:
    """The request without web addresses and words about using the browser."""
    return _COMMAND.sub(" ", _URL.sub(" ", request))


def _blocks(text: str) -> list[str]:
    """Whole lines grouped to about ``_BLOCK_CHARS``. Only a longer line is ever split, between words."""
    lines: list[str] = []
    for line in text.splitlines():
        while len(line) > _BLOCK_CHARS:
            cut = line.rfind(" ", 1, _BLOCK_CHARS)
            cut = cut if cut > 0 else _BLOCK_CHARS
            lines.append(line[:cut])
            line = line[cut:].lstrip()
        if line.strip():
            lines.append(line)
    blocks: list[str] = []
    for line in lines:
        if blocks and len(blocks[-1]) + len(line) < _BLOCK_CHARS:
            blocks[-1] += "\n" + line
        else:
            blocks.append(line)
    return blocks


def relevant_page_text(text: str, request: str, *, max_chars: int) -> str:
    """The whole page if it fits, else its opening and the best matching parts, saying what is missing."""
    if len(text) <= max_chars:
        return text
    blocks = _blocks(text)
    query = request_topic(request)
    ranked = bm25_top_segment_indices(query, blocks, top_k=len(blocks))
    # The opening names the page and holds a table's column headings.
    order = dict.fromkeys([0, *_with_rare_number(query, blocks), *ranked, *range(len(blocks))])
    room = max_chars - len(_NOTE) - 1
    picked: set[int] = set()
    for index in order:
        cost = len(blocks[index]) + len(_GAP) + 2
        if cost > room:
            if not picked and room > len(_GAP) + 2:  # Part of one block is better than only our notes (HEA-628).
                blocks[index] = blocks[index][: room - len(_GAP) - 2].rsplit(" ", 1)[0]
                picked.add(index)
                break
            continue  # HEA-641: a shorter block further down may still fit.
        room -= cost
        picked.add(index)
    out = [_NOTE]
    previous = -1
    for index in sorted(picked):
        if index != previous + 1:
            out.append(_GAP)
        out.append(blocks[index])
        previous = index
    if previous != len(blocks) - 1:
        out.append(_GAP)
    return "\n".join(out)
