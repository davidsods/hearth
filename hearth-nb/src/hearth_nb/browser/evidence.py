"""Per-turn evidence from browser navigation and tool results."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

BrowserToolName = Literal[
    "browser_open", "browser_read", "browser_extract", "browser_find_links", "browser_prefetch"
]
PageOutcome = Literal["text", "no_text", "filtered", "refused", "failed", "not_shown"]


@dataclass(frozen=True)
class PageObservation:
    tool: BrowserToolName
    requested_url: str
    final_url: str | None
    outcome: PageOutcome
    text_chars: int = 0
    link_count: int = 0
    # HEA-403: the page's document title from the backend, for verifying title claims. Not model-visible.
    page_title: str | None = None
    # HEA-425/594: why a page failed or was refused, always a fixed sentence. Never page or model text.
    failure: str = ""


PAGE_TIMEOUT = "It didn't finish loading, even after a second try. Try again later."
PAGE_SENT_AWAY = "The page tried to send the browser somewhere else while it loaded, so I stopped."
PAGE_NO_BROWSER = "Hearth's browser isn't installed on this Mac, so I can't open or use this page."
PAGE_SIGN_IN = "It needs a sign-in. Open it in your own browser to sign in."
PAGE_BOT_CHECK = "It wants proof that you're human, which I can't give. Open it in your own browser to continue."


# HEA-594: Hearth chose not to open these. The page itself may be fine.
_ASK = " If you want it, ask me to open it."
LINK_OTHER_SITE = "It leads to a different site, and I only open other sites when you ask." + _ASK
LINK_STAY_ON_PAGE = "You asked me to stay on the page you named." + _ASK
LINK_NOT_REQUESTED = "You didn't ask me to open links from the page you named." + _ASK
LINK_CLICK_UNSURE = "I can't tell if it's the link you asked me to click." + _ASK
LINK_CLICK_MANY = "More than one thing on the page matches the name you gave, so I didn't click any. Which one do you mean?"
LINK_NOT_SHOWN = "I didn't see a link to it on the page I had open." + _ASK
LINK_NOT_NAMED = "It isn't an address you gave me." + _ASK
LINK_INSECURE = "The link isn't secure (http), so I didn't follow it." + _ASK
LINK_PRIVATE = "It leads to a private address on your network or this Mac, so I didn't follow it." + _ASK
LINK_HOST_LIMIT = "I had already opened as many sites as I can for one request." + _ASK


def page_failure(status: int) -> str:
    """What an HTTP error status means for the user, and what to do next."""
    if status in {401, 407}:
        return PAGE_SIGN_IN
    if status in {404, 410}:
        return f"The site says that page doesn't exist (HTTP {status}). Check the address."
    if status == 429:
        return "The site is limiting requests right now (HTTP 429). Try again later."
    if status >= 500:
        return f"The site had a server error (HTTP {status}). Try again later."
    if status == 403:
        return "The site refused access (HTTP 403). Try opening it in your own browser."
    return f"The site returned an error (HTTP {status})."


# Blank-rendering characters outside Cf/Cc/Z*: Hangul fillers, combining grapheme
# joiner, Khmer inherent vowels, blank braille.
_BLANK_CHARS = frozenset("ᅟᅠㅤﾠ͏឴឵⠀")
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Cc", "Cs", "Co", "Cn", "Zs", "Zl", "Zp", "Mn", "Me"})


# Hearth's own words in a long page's excerpt (HEA-421).
LONG_PAGE_NOTE = "[This page is long. These are the parts that best match the request, not the whole page.]"
LONG_PAGE_GAP = "[… part of the page is left out here …]"


def _without_hearth_notes(text: str) -> str:
    from hearth_nb.browser.content import BROWSER_TRUNCATION_MARKER

    for note in (LONG_PAGE_NOTE, LONG_PAGE_GAP, BROWSER_TRUNCATION_MARKER):
        text = text.replace(note, "")
        # A preview can end partway through a note.
        start = text.rfind(note[:2])
        if start >= 0 and note.startswith(text[start:]):
            text = text[:start]
    return text


def visible_char_count(text: str) -> int:
    """Count characters a reader can actually see, after NFKC. Hearth's own notes are not page text (HEA-416)."""
    count = 0
    for ch in unicodedata.normalize("NFKC", _without_hearth_notes(text or "")):
        if ch.isspace() or ch in _BLANK_CHARS:
            continue
        if unicodedata.category(ch) in _INVISIBLE_CATEGORIES:
            continue
        count += 1
    return count


# Hearth-side copies of nanobot 0.4.2 offload details (nanobot/utils/helpers.py), so the
# preview check does not import nanobot private names. test_hea327_page_evidence.py pins them.
TOOL_RESULTS_DIR = ".nanobot/tool-results"
_UNSAFE_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*]')


def safe_tool_result_filename(name: str) -> str:
    """Mirror of nanobot safe_filename: replace unsafe path characters with underscores."""
    return _UNSAFE_FILENAME_CHARS.sub("_", name).strip()


def tool_result_reference_overhead(original_size: int) -> int:
    """Length of nanobot's truncated offload reference with an empty path and empty preview."""
    return len(
        "[tool output persisted]\n"
        "Full output saved to workspace path: \n"
        f"Original size: {original_size} chars\n"
        "Preview:\n"
        "\n...\nPreview is also truncated."
        "\nResult truncated. Read the saved file if you need the complete output."
    )
