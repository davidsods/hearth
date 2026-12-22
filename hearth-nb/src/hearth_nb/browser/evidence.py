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


# Blank-rendering characters outside Cf/Cc/Z*: Hangul fillers, combining grapheme
# joiner, Khmer inherent vowels, blank braille.
_BLANK_CHARS = frozenset("ᅟᅠㅤﾠ͏឴឵⠀")
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Cc", "Cs", "Co", "Cn", "Zs", "Zl", "Zp", "Mn", "Me"})


def visible_char_count(text: str) -> int:
    """Count characters a reader can actually see, after NFKC."""
    count = 0
    for ch in unicodedata.normalize("NFKC", text or ""):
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
