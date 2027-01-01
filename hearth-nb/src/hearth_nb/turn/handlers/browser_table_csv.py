"""Display one web table without passing its cells through the agent loop."""

from __future__ import annotations

import asyncio
import os
import re
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import quote
from uuid import uuid4

from hearth_nb.approvals import ImpactTag
from hearth_nb.approvals_store import BROWSER_TABLE_SAVE_ACTION, BROWSER_TABLE_SAVE_TTL
from hearth_nb.browser.backend import (
    BrowserPageState,
    BrowserTableCsv,
    PlaywrightBrowserBackend,
    ensure_browser_page,
    get_browser_backend,
)
from hearth_nb.browser.flags import browser_disabled_message, nb_browser_enabled
from hearth_nb.browser.handoff import navigation_barrier
from hearth_nb.browser.runtime import (
    browser_host_scope,
    browser_session,
    set_browser_session,
    signed_in_profile_turn_refusal,
)
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.flags import nb_browser_signed_in_profile_enabled
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.turn.protocol import HandlerResult

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.turn.context import TurnContext

_REQUEST = re.compile(
    r"(?:please )?(?:use (?:the|your) browser to )?(?:show(?: me)?|display) "
    r"(?:the|one|a single) (?:web )?table (?:at|on|from) (?P<url>https?://[^\s<>]+) as CSV[.!?]?",
    re.IGNORECASE,
)
_SAVE_REQUEST = re.compile(
    r"(?:please )?(?:use (?:the|your) browser to )?save "
    r"(?:(?:the|one|a single|this) (?:web )?table (?:at|on|from) (?P<url>https?://[^\s<>]+)"
    r"|this (?:web )?table(?: of [^\r\n:]+?)?) as (?:a spreadsheet|CSV)[.!?]?",
    re.IGNORECASE,
)
_SAVE_FLAG = "HEARTH_NB_BROWSER_TABLE_CSV_SAVE_ENABLED"
_SAVE_EXPIRED = "That spreadsheet preview has expired. Request a new preview."
_PREVIEW_HEADING = "Spreadsheet preview (CSV):\n"
_MAX_SNAPSHOTS = 32
_SnapshotKey = tuple[Path, str, str] | Path


@dataclass(frozen=True)
class _Snapshot:
    body: bytes
    deadline: float


_SNAPSHOTS: dict[_SnapshotKey, _Snapshot] = {}


def _forget(key: _SnapshotKey, deadline: float) -> None:
    current = _SNAPSHOTS.get(key)
    if current is not None and current.deadline == deadline:
        _SNAPSHOTS.pop(key, None)


def _remember(key: _SnapshotKey, body: bytes) -> None:
    deadline = monotonic() + BROWSER_TABLE_SAVE_TTL
    _SNAPSHOTS.pop(key, None)
    _SNAPSHOTS[key] = _Snapshot(body, deadline)
    if len(_SNAPSHOTS) > _MAX_SNAPSHOTS:
        _SNAPSHOTS.pop(next(iter(_SNAPSHOTS)))
    asyncio.get_running_loop().call_later(BROWSER_TABLE_SAVE_TTL, _forget, key, deadline)


def _snapshot(key: _SnapshotKey) -> _Snapshot | None:
    snapshot = _SNAPSHOTS.get(key)
    if snapshot is not None and snapshot.deadline <= monotonic():
        _forget(key, snapshot.deadline)
        return None
    return snapshot


def _save_enabled() -> bool:
    return os.environ.get(_SAVE_FLAG) == "1"


def _chat_folder(chat_id: str) -> str:
    return quote(chat_id, safe="").replace(".", "%2E")


def table_save_preview(destination: str, prompt: str) -> str | None:
    snapshot = _snapshot(Path(destination))
    if snapshot is None:
        return None
    # The extractor has already normalized embedded newlines. Limit the chat
    # copy only, keeping the sanitized CSV bytes untouched for the save.
    rows = snapshot.body.decode("utf-8").split("\r\n")[:6]
    excerpt = "\n".join(
        (row if len(row) <= 240 else row[:239] + "…").replace("`", "｀")
        for row in rows if row
    )
    return f"{_PREVIEW_HEADING}```\n{excerpt}\n```\n\n{prompt}"


def _request_save(ctx: TurnContext, root: Path, body: bytes) -> str:
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    ctx.approval_gate = gate = ctx.approval_gate or approval_gate_for(ctx.settings)
    destination = root / "files" / _chat_folder(str(ctx.chat_id)) / f"table-{uuid4().hex}.csv"
    result = gate.request(
        ctx.chat_id, action_type=BROWSER_TABLE_SAVE_ACTION, impact=ImpactTag.OUTBOUND,
        summary=f"Destination: {destination}", user_id=ctx.user_id,
        payload={"destination": str(destination)},
    )
    pending = gate.get_pending(ctx.chat_id)
    if pending and pending.action_type == BROWSER_TABLE_SAVE_ACTION and pending.payload.get("destination") == str(destination):
        _remember(destination, body)
        preview = table_save_preview(str(destination), pending.payload["confirm_prompt"])
        if preview is not None:
            return _CsvReply(preview)
    return result


def register_table_save_executor(gate: ApprovalGate, root: Path) -> None:
    def save(payload: dict) -> str:
        if not _save_enabled() or scheduled_run_active():
            return "Saving browser tables as spreadsheets is disabled."
        destination = Path(payload["destination"])
        chat_folder = _chat_folder(payload["_hearth_chat_id"])
        if destination.parent != root / "files" / chat_folder:
            return _SAVE_EXPIRED
        snapshot = _snapshot(destination)
        if snapshot is None:
            return _SAVE_EXPIRED
        _forget(destination, snapshot.deadline)
        try:
            with ExitStack() as cleanup:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                directory = os.open(root.anchor, flags)
                cleanup.callback(os.close, directory)
                for component in root.parts[1:]:
                    directory = os.open(component, flags, dir_fd=directory)
                    cleanup.callback(os.close, directory)
                for component in ("files", chat_folder):
                    with suppress(FileExistsError):
                        os.mkdir(component, mode=0o700, dir_fd=directory)
                    directory = os.open(component, flags, dir_fd=directory)
                    cleanup.callback(os.close, directory)
                staged = "." + destination.name
                fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
                cleanup.callback(os.unlink, staged, dir_fd=directory)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(snapshot.body)
                try:
                    os.link(staged, destination.name, src_dir_fd=directory, dst_dir_fd=directory)
                except FileExistsError:
                    return f"A file already exists at {destination}. I left it as it was."
        except OSError:
            return f"I couldn't save the spreadsheet to {destination}."
        return f"Saved the spreadsheet to {destination}"

    gate.register_executor(BROWSER_TABLE_SAVE_ACTION, save)


_NOT_OPEN = "I couldn't open that page for CSV export."


class _CsvReply(str):
    """Preserve the exact CSV when the chat pipeline adds offers to plain strings."""


class BrowserTableCsvHandler:
    name = "browser_table_csv"

    def match(self, ctx: TurnContext) -> bool:
        text = ctx.user_text.strip()
        return (
            (ctx.reply_target_text or "").startswith(_PREVIEW_HEADING)
            or _REQUEST.fullmatch(text) is not None
            or _SAVE_REQUEST.fullmatch(text) is not None
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        # Telegram supplies quoted reply text separately from thread history.
        if (ctx.reply_target_text or "").startswith(_PREVIEW_HEADING):
            ctx.reply_target_text = None
        text = ctx.user_text.strip()
        save = _SAVE_REQUEST.fullmatch(text)
        request = save or _REQUEST.fullmatch(text)
        if request is None:
            return None
        reply = await self._reply(ctx, request["url"], save=save is not None)
        # A future turn must never replay this reply as model context.
        return HandlerResult(reply=reply, remember_history=False)

    async def _reply(self, ctx: TurnContext, url: str | None, *, save: bool) -> str:
        if save and not _save_enabled():
            return "Saving browser tables as spreadsheets is disabled."
        if not nb_browser_enabled():
            return browser_disabled_message()
        if os.environ.get("HEARTH_NB_BROWSER_TABLE_CSV_ENABLED") != "1":
            return "Browser table CSV export is disabled."
        if refusal := signed_in_profile_turn_refusal():
            return refusal
        if nb_browser_signed_in_profile_enabled():
            return "Browser table CSV export is unavailable in the signed-in browser."

        from hearth_nb.send_turn import in_media_caption_turn

        trusted_sender = bool(ctx.user_id) and not scheduled_run_active() and not in_media_caption_turn()
        if save and not trusted_sender:
            return "Request the spreadsheet in a text message from a verified sender."
        root = Path(ctx.settings.data_dir).resolve()
        owner = (root, str(ctx.chat_id), str(ctx.user_id))
        if url is None:
            snapshot = _snapshot(owner)
            if snapshot is None:
                return "I don't have a recent table from you in this chat. Send me the page URL."
            body = snapshot.body
        else:
            if trusted_sender and _save_enabled() and not save:
                _SNAPSHOTS.pop(owner, None)
            export = await self._extract(url)
            if isinstance(export, str):
                return export
            body = export.csv_bytes
        if save:
            return _request_save(ctx, root, body)
        if trusted_sender and _save_enabled():
            _remember(owner, body)
        return _CsvReply(body.decode("utf-8"))

    async def _extract(self, url: str) -> BrowserTableCsv | str:
        scope = browser_host_scope()
        if scope is None or scope.handoff or not scope.may_open_url(url)[0]:
            return _NOT_OPEN
        browser = browser_session()
        if browser is None:
            browser = await get_browser_backend()
            set_browser_session(browser)
        if not isinstance(browser, PlaywrightBrowserBackend) or browser.signed_in_profile or browser.manual_control:
            return _NOT_OPEN
        if scope.actions_enabled:
            labels = " ".join(label for href, label in (browser.page.links or ()) if href == url) if browser.page else ""
            if navigation_barrier(
                url, labels, signed_in_profile=scope.is_site_link(url) or scope.is_named_link(url), reading=scope.reading,
            ):
                return _NOT_OPEN
        with user_egress_tool("browser_open", declared_hosts=tuple(sorted(scope.allowed_hosts()))):
            page, _ = await ensure_browser_page(browser, tool="browser_open", scope=scope, url=url)
        if not isinstance(page, BrowserPageState) or scope.handoff:
            return _NOT_OPEN

        export = await browser.extract_table_csv()
        if export is None:
            return "I couldn't read one supported visible table on that page."
        return export
