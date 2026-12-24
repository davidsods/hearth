"""HEA-454: is a fetched search page about what was asked? (ported idea: HEA-82 / PIP-54)."""

from __future__ import annotations

import re
from urllib.parse import unquote

from hearth_nb.place_names import _ALIASES, _PLACE_INTENT, primary_place_label
from hearth_nb.web_content_sanitize import page_plaintext_from_tool_payload
from hearth_nb.web_turn_reply import search_key_terms

# The marker phrase is one web_turn_context reads as "not grounded".
NOT_GROUNDED_TOOL_RESULT = (
    "The page I read did not contain a reliable answer to this question. "
    "Do not invent an answer and do not cite unrelated URLs."
)

# Words that appear on unrelated pages too often to show a page is on topic.
_GENERIC = frozenset(
    "recent current latest new today tomorrow tonight now this most "
    "news page home website check look could would please".split()
)


def page_answers_query(url: str, page: str, *, user_query: str, search_query: str) -> bool:
    """False only when no distinctive term, or a named weather city, is on the page.

    Terms come from both the user's words and the model's search query, so a
    follow-up such as "check that again" is judged by what was searched.
    """
    terms = (search_key_terms(user_query) | search_key_terms(search_query)) - _GENERIC
    # Plain text only: the fence nonce is random hex and can spell a term such as "f1".
    haystack = f"{unquote(url)} {page_plaintext_from_tool_payload(page)}".lower()
    # Short terms must be whole words; longer ones may be inflected.
    if terms and not any(
        re.search(rf"\b{re.escape(term)}\b", haystack) if len(term) <= 3 else term in haystack
        for term in terms
    ):
        return False
    if _PLACE_INTENT.search(user_query):
        place = primary_place_label(user_query)
        # Only full city names we know; free-text places ("in the hills") vary too much.
        if place in _ALIASES.values() and place.split(",")[0].lower() not in haystack:
            return False
    return True


def inline_pages_answer_query(body: str, *, user_query: str, search_query: str) -> bool:
    """The same test for search results that already carry ``Content from`` blocks."""
    for block in re.split(r"(?=^Content from )", body, flags=re.MULTILINE)[1:]:
        url = block.split("\n", 1)[0].removeprefix("Content from ").rstrip(":")
        if page_answers_query(url, block, user_query=user_query, search_query=search_query):
            return True
    return False
