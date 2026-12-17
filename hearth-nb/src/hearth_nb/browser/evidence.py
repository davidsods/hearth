"""Per-turn evidence from browser navigation and tool results."""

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
