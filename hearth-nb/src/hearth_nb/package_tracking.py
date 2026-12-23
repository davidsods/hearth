"""HEA-100: package tracking, fixed grammar. Fetches only via ResearchWebPageTool.
The watch is a small stand-in for the HEA-88 watcher, which is not on main yet."""

from __future__ import annotations

import asyncio
import html
import logging
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from hearth_nb.flags import flag_env_value
from hearth_nb.tools.web import ResearchWebPageTool
from hearth_nb.web_content_sanitize import page_plaintext_from_tool_payload

if TYPE_CHECKING:
    from hearth_nb.tracing_hook import TracingHook

logger = logging.getLogger(__name__)

TOOL_NAME = "track_package"
_WATCH_SECONDS = 30 * 86400
_CARRIERS = (  # name, number regex, public status page
    ("UPS", r"1Z[0-9A-Z]{16}", "https://www.ups.com/track?tracknum={}"),
    ("USPS", r"(?:9[1-5]|70)\d{18,20}|[A-Z]{2}\d{9}US", "https://tools.usps.com/go/TrackConfirmAction?tLabels={}"),
    ("Amazon", r"TBA\d{12}", "https://track.amazon.com/tracking/{}"),
    ("FedEx", r"\d{12}|\d{15}|96\d{18}(?:\d{2})?", "https://www.fedex.com/fedextrack/?trknbr={}"),
    ("DHL", r"\d{10}|JJ?D\d{16,20}", "https://www.dhl.com/en/express/tracking.html?AWB={}"),
)
_CANDIDATE = re.compile(
    r"(?<![0-9A-Za-z])(?:1Z(?: ?[0-9A-Z]){16}|[A-Z]{2}(?: ?\d){9} ?US|TBA\d{12}|JJ?D\d{16,20}"
    r"|\d(?: ?\d){9,21})(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_C = r"(?:(?:ups|usps|fedex|dhl|amazon) )?"
_THING = r"(?:package|parcel|shipment|order)"
_POLITE = r"(?:please[, ]+)?(?:(?:can|could|would) you (?:please )?)?"
_LABELED_ASK = (
    rf"{_POLITE}(?:(?:where(?:'s| is)|(?:what(?:'s| is) (?:the )?)?status (?:of|for)"
    rf"|(?:check(?: on)?|show|find|look up)(?: me)?|track) (?:(?:my|the|this) )?"
    rf"(?:{_C}{_THING}(?: (?:id|number))?[ ,.?!:]+(?:with |using )?)?)?"
    rf"{_C}tracking(?: (?:id|number))?[ ,:#-]+"
)
_ASK = (
    rf"(?:(?:please |can you )?(?:track|check(?: on)?)(?: this| my)? {_C}(?:{_THING} |(?:tracking )?number )?:? ?#"
    rf"|where(?:'s| is) (?:(?:my|this) )?{_C}(?:{_THING})?[?:,]?(?: ?#| tracking(?: number)? ?:? ?(?:# ?)?#)?"
    rf"|(?:what's the )?status (?:of|for) #)"
)
_BARE = rf"{_C}(?:tracking(?: number)? ?:? ?)?#"
_NOTIFY = (
    r"(?:please )?(?:tell me|let me know|ping me|notify me) when (?:it|my (?:package|parcel|order)|#)"
    r"(?:'s| is| gets| has been)? ?(?:delivered|arrives)"
)
_WATCH = rf"(?:(?:{_ASK}|{_BARE})[ .,;!?]*(?:and )?)?{_NOTIFY}(?:[ :,]+#)?"
_STOP = rf"(?:please )?(?:stop|cancel) (?:watching|tracking)(?: my| the| this)?(?: {_THING}(?: #)?| #)"
_STATE = r"(delivered|out for delivery|in transit|label created|delayed|exception)"
_STATUS_LINES = (  # labelled lines only: a progress bar's bare "Delivered" must not count
    rf"(?im)^(?:(?:current|shipment|delivery|tracking) )?status ?[:\-] ?{_STATE}(?=$|[.,]| on | at )",
    r"(?im)^your (?:item|package|parcel|shipment) (?:(?:was|has been) (delivered)|is (out for delivery|in transit))\b",
)
_SAFE = r"([\w ,:/.\-()']{3,100})$"
_LAST_SCAN = re.compile(rf"^(?:last|latest) (?:scan|update|event) ?[:\-] ?{_SAFE}", re.I | re.M)
_ETA = re.compile(rf"^(?:(?:estimated|expected|scheduled) delivery(?: date)?|eta) ?[:\-] ?{_SAFE}", re.I | re.M)


def package_tracking_enabled() -> bool:
    return flag_env_value("HEARTH_NB_PACKAGE_TRACKING_ENABLED")


def detect_carrier(number: str) -> str | None:
    cleaned = re.sub(r"\s", "", number).upper()
    return next((name for name, rx, _ in _CARRIERS if re.fullmatch(rx, cleaned)), None)


def explicit_tracking_id(text: str) -> str | None:
    text = " ".join(text.replace("’", "'").split()).rstrip(" .!?")
    match = re.fullmatch(
        rf"{_LABELED_ASK}({_CANDIDATE.pattern}|(?=[A-Z0-9-]*[0-9])[A-Z0-9-]+)", text, re.I | re.ASCII,
    )
    return match[1].replace(" ", "").upper() if match else None


def parse_request(text: str) -> tuple[str, str | None] | None:
    """(action, number) for the fixed phrasings; None leaves the turn to the model."""
    found = [m for m in _CANDIDATE.finditer(text) if detect_carrier(m.group())]
    if len(found) > 1:
        return None
    number = re.sub(r"\s", "", found[0].group()).upper() if found else None
    shape = text[: found[0].start()] + "#" + text[found[0].end() :] if found else text
    shape = " ".join(shape.replace("’", "'").lower().split()).rstrip(" .!?")
    for action, pattern in (("stop", _STOP), ("watch", _WATCH)):
        if re.fullmatch(pattern, shape):
            return action, number
    if labeled := explicit_tracking_id(text):
        return ("status", labeled) if detect_carrier(labeled) else None
    if re.fullmatch(_ASK, shape):
        return "status", number
    # A lone 10-digit number is more likely a phone number than a DHL waybill.
    if number and re.fullmatch(_BARE, shape) and (shape != "#" or not re.fullmatch(r"\d{10}", number)):
        return "status", number
    return None


@dataclass(frozen=True)
class Status:
    state: str | None = None
    last_scan: str | None = None
    eta: str | None = None
    problem: str | None = None  # "disabled" or "unreachable"


def parse_status(page: str) -> Status:
    body = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
    body = html.unescape(re.sub(r"<[^>]*>", "", re.sub(r"(?i)<(?:br|/p|/div|/li|/tr|/h\d)\b[^>]*>", "\n", body)))
    body = "\n".join(" ".join(line.split()) for line in body.splitlines())
    hit = next((m for rx in _STATUS_LINES if (m := re.search(rx, body))), None)
    scan, eta = _LAST_SCAN.search(body), _ETA.search(body)
    state = next(g for g in hit.groups() if g).lower() if hit else None
    return Status(state, scan[1] if scan else None, eta[1] if eta else None)


def _url(number: str) -> str:
    return next(url for name, _, url in _CARRIERS if name == detect_carrier(number)).format(number)


def tracking_link(number: str) -> str | None:
    number = "".join(number.split()).upper()
    return _url(number) if detect_carrier(number) else None


async def fetch_status(number: str) -> Status:
    result = str(await ResearchWebPageTool().execute(url=_url(number)))
    if result.startswith("Web research is disabled"):
        return Status(problem="disabled")
    if result.startswith("TOOL_ERROR"):
        return Status(problem="unreachable")
    return parse_status(page_plaintext_from_tool_payload(result))


def format_status(number: str, status: Status) -> str:
    label = f"{detect_carrier(number)} {number}"
    if status.problem == "disabled":
        return f"I can't check {label} because web access is turned off."
    if status.problem:
        return f"I couldn't reach the carrier for {label}. Check it here: {_url(number)}"
    if not status.state:
        return f"I opened the carrier page for {label} but couldn't read a status. Check it here: {_url(number)}"
    return f"{label}: {status.state}.\nLast scan: {status.last_scan or 'not shown'}\nETA: {status.eta or 'not shown'}"


def _db(data_dir: Path) -> sqlite3.Connection:
    folder = Path(data_dir).expanduser() / "nb"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "package_watches.sqlite")
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE IF NOT EXISTS packages (chat_id TEXT, number TEXT, watching INTEGER DEFAULT 0,"
        " state TEXT, since REAL DEFAULT 0, seen REAL, PRIMARY KEY (chat_id, number))"
    )
    return db


async def handle_package_turn(
    text: str, *, chat_id: str, data_dir: Path, tracing_hook: TracingHook | None = None
) -> str | None:
    request = parse_request(text)
    if request is None:
        if explicit_tracking_id(text):
            return "Send me the tracking number (UPS, USPS, FedEx, DHL or Amazon TBA)."
        return None
    action, number = request
    with closing(_db(data_dir)) as db, db:
        if number is None:
            row = db.execute(
                "SELECT number FROM packages WHERE chat_id=? ORDER BY seen DESC", (chat_id,)
            ).fetchone()
            if row is None:
                return "Send me the tracking number (UPS, USPS, FedEx, DHL or Amazon TBA)."
            number = row["number"]
        key = (chat_id, number)
        if action == "stop":
            cur = db.execute("UPDATE packages SET watching=0 WHERE chat_id=? AND number=? AND watching=1", key)
            return f"Stopped watching {number}." if cur.rowcount else f"I wasn't watching {number}."
    status = await fetch_status(number)
    if tracing_hook is not None:
        tracing_hook.record_deterministic_tool(TOOL_NAME)
    reply = format_status(number, status)
    if status.problem == "disabled":
        return reply
    delivered = status.state == "delivered"
    with closing(_db(data_dir)) as db, db:
        db.execute("INSERT OR IGNORE INTO packages (chat_id, number) VALUES (?,?)", key)
        # An active watch's state is the poller's baseline for delivery alerts.
        db.execute(
            "UPDATE packages SET seen=?, state=COALESCE(?, state) WHERE chat_id=? AND number=?"
            " AND (watching=0 OR ?='watch')",
            (time.time(), status.state, *key, action),
        )
        if action == "watch" and delivered:
            db.execute("UPDATE packages SET watching=0 WHERE chat_id=? AND number=?", key)
        elif action == "watch":
            db.execute(
                "UPDATE packages SET watching=1, since=? WHERE chat_id=? AND number=? AND watching=0",
                (time.time(), *key),
            )
    if action == "watch" and not delivered:
        reply += "\nI'll check every 30 minutes and tell you when it changes or is delivered."
    return reply


async def check_watches(data_dir: Path, deliver: Callable[[str, str], Awaitable[None]]) -> None:
    with closing(_db(data_dir)) as db:
        rows = db.execute("SELECT * FROM packages WHERE watching=1").fetchall()
    for row in rows:
        number, key = row["number"], (row["chat_id"], row["number"])
        status = await fetch_status(number)
        expired = time.time() - row["since"] > _WATCH_SECONDS
        if status.state and status.state != row["state"]:
            state, watching = status.state, int(status.state != "delivered" and not expired)
            message = format_status(number, status)
        elif expired:
            state, watching = row["state"], 0
            message = f"I stopped watching {number} after 30 days without seeing it delivered."
        else:
            continue
        # Claim before sending, so overlapping or repeated checks cannot ping twice.
        with closing(_db(data_dir)) as db, db:
            claimed = db.execute(
                "UPDATE packages SET state=?, watching=? WHERE chat_id=? AND number=? AND watching=1 AND state IS ?",
                (state, watching, *key, row["state"]),
            ).rowcount
        if not claimed:
            continue
        try:
            await deliver(row["chat_id"], message)
        except Exception as exc:  # noqa: BLE001 — undo the claim and retry next run
            logger.warning("package alert not sent: %s", type(exc).__name__)
            with closing(_db(data_dir)) as db, db:
                db.execute("UPDATE packages SET state=?, watching=1 WHERE chat_id=? AND number=?", (row["state"], *key))


_TASK: asyncio.Task[None] | None = None


def start_package_watch(settings: Any, deliver: Callable[[str, str], Awaitable[None]]) -> None:
    """Check every 30 minutes. Sleeps first: at startup Telegram cannot send yet."""
    global _TASK
    if not package_tracking_enabled() or (_TASK is not None and not _TASK.done()):
        return

    async def _loop() -> None:
        while True:
            await asyncio.sleep(1800)
            try:
                await check_watches(settings.data_dir, deliver)
            except Exception as exc:  # noqa: BLE001 — keep watching
                logger.warning("package watch failed: %s", type(exc).__name__)

    _TASK = asyncio.create_task(_loop())


def stop_package_watch() -> None:
    global _TASK
    if _TASK is not None:
        _TASK.cancel()
        _TASK = None
