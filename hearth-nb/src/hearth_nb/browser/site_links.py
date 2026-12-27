"""When an ordinary request lets Hearth open links on the site the user named (HEA-576).

"Open https://site.example and find the return policy" needs a second page on that site. The
strict parser in ``scope.py`` still decides every other link, including links to other hosts.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from hearth_nb.flags import nb_browser_site_links_enabled

_PAGE_ONLY = re.compile(
    r"\b(?:only|just)\b[^.!?;\n]*\b(?:this|that|the|one|first|home) ?page\b"
    r"|\b(?:this|that|the|one|first|home) ?page (?:only|alone)\b|\bstay on\b|\bnothing else\b"
)
# The user gave exact local edits, so the page they named is the whole task.
_LOCAL_EDIT = re.compile(r"#[a-z]|\b(?:fill|submit)\b")
# Facts about the opened page itself, which need no other page.
_THIS_PAGE = (
    r"(?:(?:the|its) )?(?:(?:page|main|final) )?(?:heading|title|headline|summary)\b"
    r"|what (?:it|the page|this page) says\b|what you (?:see|find|found)\b|what(?:'s| is) on (?:it|the page)\b"
)
_GOAL = re.compile(
    rf"\b(?:find(?: out)?|look (?:for|up)|locate|search for|figure out|check|tell me|let me know) (?!{_THIS_PAGE})[a-z]"
    r"|\b(?:follow|click(?: through)?(?: on| to)?|go to|navigate to|open|visit)"
    r" (?!this\b|that\b)(?:(?:the|their|its) )?(?!the\b|page\b|link\b)(?:[\w'-]+ ){1,4}(?:link|page|section|tab)\b"
    r"|\b(?:what|which|who|when|where|how|does|do|is|are|can)\b[^.!?\n]*\?"
)


_NO_LINKS = re.compile(
    r"\b(?:(?:not|never|don't|without|avoid) (?:open|follow|click|visit)(?:ing)?\b[^.!?;,\n]{0,20}"
    r"\b(?:links?|(?:other|another|more) pages?)|no links)\b"
)


def stay_on_page_requested(text: str) -> bool:
    """The user limited Hearth to the page they named, in words that say so."""
    folded = " ".join(text.replace("\u2019", "'").lower().split())
    return bool(_PAGE_ONLY.search(folded) or _NO_LINKS.search(folded))


def site_links_requested(text: str) -> bool:
    """The user named a site and asked for something on it, without limiting Hearth to one page."""
    if not nb_browser_site_links_enabled():
        return False
    from hearth_nb.browser.scope import (
        _APOSTROPHE_TRANSLATION, _INTENT_ADDRESS, _NON_PLAIN_TEXT, _PROHIBITION, _mask_intent_address,
        hosts_named_in_user_turn,
    )

    body = text.replace("\r", "\n").translate(_APOSTROPHE_TRANSLATION).lower()
    if "\0" in body or _NON_PLAIN_TEXT.search(body) or not hosts_named_in_user_turn(text):
        return False
    masked = _INTENT_ADDRESS.sub(_mask_intent_address, body)
    if _PROHIBITION.search(masked) or _PAGE_ONLY.search(masked) or _LOCAL_EDIT.search(masked):
        return False
    return _GOAL.search(" ".join(masked.split())) is not None


def site_host(host: str) -> str:
    """``www.site.example`` and ``site.example`` are one site; other subdomains are not."""
    return host.removeprefix("www.")


def same_site(first: str, second: str) -> bool:
    """Same host and port, never moving from https to http."""
    try:
        a, b = urlsplit(first), urlsplit(second)
        return (
            bool(a.hostname) and site_host(a.hostname) == site_host(b.hostname or "")
            and (a.port == b.port or {a.port, b.port} <= {None, 80, 443})
            and not (a.scheme == "https" and b.scheme == "http")
        )
    except ValueError:
        return False
