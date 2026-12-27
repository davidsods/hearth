"""The words of a request without the web addresses in it (HEA-592).

"Open https://site.example/tickets/list" asks for a page, not for a list. Feature routing and
the reply checks look for words such as "list" or "calendar", so they read this text instead.
"""

from __future__ import annotations

import re

from hearth_nb.browser.flags import nb_browser_enabled

_PLACEHOLDER = "page.example"
_CHARS = r"[^\s<>\"'“”«»‹›`]"
_URL = re.compile(rf"\bhttps?://{_CHARS}+", re.IGNORECASE)
# "site.example/list", only trusted as an address when the user names the browser.
_BARE_ADDRESS = re.compile(
    rf"(?<![\w.@/~-])(?:[\w-]+\.)+[a-z][\w-]*(?::\d+)?(?P<path>[/?#]{_CHARS}*)?", re.IGNORECASE
)
_FILE_NAME = re.compile(
    r"\.(?:pdf|txt|md|markdown|docx?|xlsx?|csv|tsv|pptx?|pages|numbers|key|rtf|html?|json|png|jpe?g|heic|zip)$",
    re.IGNORECASE,
)
_TRAILING = ".,;:!?)]}"


def _placeholder(match: re.Match[str]) -> str:
    raw = match.group(0)
    address = raw.rstrip(_TRAILING)
    scheme = "https://" if "://" in address else ""
    if not scheme and not match["path"] and _FILE_NAME.search(address):
        return raw
    return scheme + _PLACEHOLDER + raw[len(address):]


def request_words(text: str) -> str:
    """``text`` with each web address replaced by a neutral one; unchanged with the browser off."""
    if not text or not nb_browser_enabled():
        return text
    from hearth_nb.turn_policy import user_message_wants_browser_read_turn

    words = _URL.sub(_placeholder, text)
    if user_message_wants_browser_read_turn(text):
        words = _BARE_ADDRESS.sub(_placeholder, words)
    return words
