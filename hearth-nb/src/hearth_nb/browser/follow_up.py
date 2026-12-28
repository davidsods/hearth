"""Clicking something by name in the message after a browser task (HEA-668).

"Now click Returns" becomes "Open <the last page> and click Returns", before Hearth chooses a route. The
full request then passes every check it would have passed if the user had typed it, on a freshly opened page.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb.browser.named_click import _QUOTES, _plain, named_clicks
from hearth_nb.browser.site_links import same_site
from hearth_nb.flags import nb_browser_click_by_name_enabled

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext

KEEP_SECONDS = 600
CHANGES_LOST = (
    "I closed that page after my last reply, so what I changed on it is gone. "
    "Send me all the steps in one message, starting with the page's address, and I'll do them together."
)
_LEAD = re.compile(
    r"(?:(?:ok|okay|great|thanks|now|then|next|and|please|(?:can|could|would|will) you)\b[,:.!]?\s+)*", re.IGNORECASE)
_CLICK = re.compile(r"click\s+\S", re.IGNORECASE)
_Key = tuple[Path, str, str]


@dataclass(frozen=True)
class _LastPage:
    page: str
    user_id: str
    labels: tuple[str, ...]  # What Hearth asked the user to choose between. Only compared, never repeated.
    changed: bool
    until: float


_LAST: dict[_Key, _LastPage] = {}


def _address(scope) -> str:
    """The page the user last asked for, or an empty string."""
    if scope.current_page in scope.user_pages:
        return scope.current_page
    if clicked := scope.clicked_page:
        # The full request is kept in chat history, so an address with details in it isn't used.
        return clicked if "?" not in clicked and any(same_site(page, clicked) for page in scope.user_pages) else ""
    return next(iter(scope.user_pages)) if len(scope.user_pages) == 1 else ""


def remember_page(ctx: TurnContext) -> None:
    """Keep where this turn ended, for the next message in the same chat."""
    from hearth_nb.browser.runtime import browser_host_scope
    from hearth_nb.scheduled_tasks.guard import scheduled_run_active

    scope = browser_host_scope()
    if (
        scope is None or not nb_browser_click_by_name_enabled() or scheduled_run_active() or ctx.file_context
        or scope.handoff or scope.failure or scope.signed_in_profile or scope.unresolved_open_failures
        or not (page := _address(scope))
    ):
        return
    now = time.monotonic()
    for key in [key for key, last in _LAST.items() if last.until < now]:
        del _LAST[key]
    _LAST[ctx.settings.data_dir.resolve(), ctx.trace_channel, ctx.chat_id] = _LastPage(
        page, str(ctx.user_id or ""), scope.unclear_labels, any(scope.edits.values()), now + KEEP_SECONDS)


def _chosen(text: str, labels: tuple[str, ...]) -> str:
    """The user's answer to "which one?" as a click command, if it means exactly one of the labels."""
    words = re.sub(r"^the | (?:one|link|box)$", "", _plain(_LEAD.sub("", text, count=1)).rstrip(".!"))
    if len(words) < 3 or '"' in words:
        return ""
    plain = [_plain(label) for label in labels]
    if plain.count(words) == 1:
        return f'click "{words}"'
    return f"click {words}" if sum(bool(re.search(rf"(?<!\w){re.escape(words)}(?!\w)", label)) for label in plain) == 1 else ""


def full_request(text: str, *, data_dir: Path, channel: str, chat_id: str, user_id: str | None, typed: bool) -> tuple[str, str]:
    """The request this follow-up stands for, or a reply to send instead. Both are empty for any other message."""
    from hearth_nb.approvals import _TELEGRAM_VOICE_REPLY
    from hearth_nb.scheduled_tasks.guard import scheduled_run_active
    from hearth_nb.send_turn import in_media_caption_turn

    if not _LAST or scheduled_run_active():
        return "", ""
    last = _LAST.pop((data_dir.resolve(), channel, chat_id), None)  # Only the next message can use it.
    if (
        last is None or not nb_browser_click_by_name_enabled() or not typed or last.until < time.monotonic()
        or last.user_id != str(user_id or "") or in_media_caption_turn() or _TELEGRAM_VOICE_REPLY.get()
    ):
        return "", ""
    text = text.strip()
    if len(text) > 300 or "\n" in text or "://" in text:
        return "", ""
    command = _LEAD.sub("", text.translate(_QUOTES), count=1)
    if not _CLICK.match(command):
        command = _chosen(text, last.labels)
    request = f"Open {last.page} and {command[0].lower()}{command[1:]}" if command else ""
    clicks = named_clicks(request) if request else ()
    if not clicks or any(click.page != last.page for click in clicks):
        return "", ""
    return ("", CHANGES_LOST) if last.changed else (request, "")
