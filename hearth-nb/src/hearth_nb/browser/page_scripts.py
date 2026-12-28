"""When a page may run its own scripts, and when its content didn't arrive (HEA-607)."""

from __future__ import annotations

import re

SCRIPT_WAIT_SECONDS = 2.0
_THIN_TEXT_CHARS = 80
# A clause that starts with one of these asks for a change on the page.
_EDIT_REQUEST = re.compile(
    r"(?:^|[.!?,;:\n]|\b(?:and|then|to|or|please|you|now|first|next|finally|also|just|go ahead and)\b)\s*"
    r"(?:browser_)?(?:click(?! through)|tap|press|fill|type|enter|tick|untick|uncheck|check (?:off|(?:the |that |this )?box)"
    r"|select|choose|toggle|turn (?:on|off)|switch (?:on|off)|set|change|update|add|put|remove|delete|submit|send|post"
    r"|book|reserve|order|buy|register|sign up)\b",
    re.IGNORECASE,
)
_PLACEHOLDER = re.compile(
    r"\W*(?:(?:loading|please wait|just a moment|one moment)\b[^.!?\n]{0,40}"
    r"|[^.!?\n]{0,60}\benable javascript\b[^.!?\n]{0,60})?\W*", re.IGNORECASE,
)

NO_SCRIPTS_NOTE = (
    "Hearth opened this page without running its scripts, so content may be missing. "
    "If what the user asked for isn't here, say the page needs its scripts to show it. Don't guess."
)
NOT_LOADED_NOTE = (
    "This page's content did not load, so what the user asked for isn't here. "
    "Tell the user the page didn't show its content. Don't guess."
)


def asks_for_change(request: str) -> bool:
    return bool(_EDIT_REQUEST.search(request))


def is_placeholder(text: str) -> bool:
    """Whether the page shows nothing, or only a loading message."""
    return _PLACEHOLDER.fullmatch(text or "") is not None


def missing_content_note(html: str, text: str, *, scripts_ran: bool, title: str | None = None) -> str:
    if "<script" not in (html or "").lower():
        return ""
    if scripts_ran:
        # HEA-642: an empty page falls back to its markup, which may hold only the title.
        only_title = bool(title) and " ".join((text or "").split()) == " ".join(title.split())
        return NOT_LOADED_NOTE if only_title or is_placeholder(text) else ""
    return NO_SCRIPTS_NOTE if len(" ".join((text or "").split())) < _THIN_TEXT_CHARS else ""
