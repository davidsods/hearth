"""Watch store (``hearth.db``), checks and the nanobot cron tick (HEA-88).

An alert is delivered first and the new state saved after, so a failed send is
retried at the next check and a saved change never alerts again after restart.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from croniter import croniter
from nanobot.cron.service import CronService
from nanobot.cron.types import CronJob, CronJobState, CronPayload, CronSchedule
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from hearth_nb.egress_hosts import host_from_https_url
from hearth_nb.egress_policy import user_egress_tool
from hearth_nb.quiet_hours import active_gate
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.routine_manager import record_outcome
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.store.db import get_hearth_db
from hearth_nb.watch.extract import diff_excerpt, has_phrase, looks_in_stock, main_text, read_number
from hearth_nb.watch.privacy import redact_watch_text, url_has_credentials, watch_url_label
from hearth_nb.web_content_sanitize import page_plaintext_from_tool_payload
from hearth_nb.web_search_runtime import fetch_https_page_result

logger = logging.getLogger(__name__)

MIN_INTERVAL_MIN = 15
CREDENTIAL_URL_MESSAGE = "Remove the credential from the URL and send the page link again."
_FAILURES_BEFORE_ALERT = 3
_TICK_MS = 60_000
PAUSED = 1e12  # a next check this far out never comes due
_MAX_HTML_CHARS = 2_000_000
_SAME = "chat_id=? AND url=? AND kind=? AND price=?"
_ACTIVE: WatchService | None = None

Fetch = Callable[[str], Awaitable["str | None"]]
Deliver = Callable[[str, str], Awaitable[None]]


def watch_page_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value("HEARTH_NB_WATCH_PAGE_ENABLED")


@dataclass(frozen=True)
class WatchSchedule:
    cron_expr: str
    tz: str
    label: str

    def next_check(self, now: float) -> float:
        start = datetime.fromtimestamp(now, tz=ZoneInfo(self.tz))
        return croniter(self.cron_expr, start).get_next(datetime).timestamp()


def watch_cadence(schedule: str, interval_min: int) -> str:
    return json.loads(schedule)["label"] if schedule else f"every {interval_min} minutes"


class WatchArgs(BaseModel):
    """Validated ``watch_page`` arguments."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    url: str = Field(max_length=2000)
    kind: Literal["change", "appears", "disappears", "in_stock", "below", "above", "condition"] = "change"
    value: str = Field(default="", max_length=200)
    number_is_price: bool = False
    interval_minutes: int = Field(default=60, ge=MIN_INTERVAL_MIN, le=10_080)

    @field_validator("url")
    @classmethod
    def _web_url(cls, url: str) -> str:
        parts = urlsplit(url)
        if not host_from_https_url(url) or parts.username is not None:
            raise ValueError("need an http(s) link without a username or password")
        if url_has_credentials(parts):
            raise PydanticCustomError("watch_url_credential", CREDENTIAL_URL_MESSAGE)
        return url.partition("#")[0]

    @model_validator(mode="after")
    def _value_fits_kind(self) -> WatchArgs:
        if self.kind in ("appears", "disappears", "condition") and not self.value.strip():
            raise ValueError("need the text to look for")
        if self.kind in ("below", "above"):
            float(self.value)
        return self


def describe(kind: str, value: str, price: bool) -> str:
    noun = "price" if price else "first number on the page"
    return {
        "change": "any change to the main content",
        "appears": f'"{value}" appearing',
        "disappears": f'"{value}" disappearing',
        "in_stock": "it coming back in stock",
        "below": f"the {noun} dropping below {value}",
        "above": f"the {noun} going above {value}",
        "condition": f'this: "{value}"',
    }[kind]


def condition_met(kind: str, value: str, price: bool, text: str) -> bool | None:
    """None means the page cannot be judged (no price or number found)."""
    if kind in ("below", "above"):
        number = read_number(text, price=price)
        if number is None:
            return None
        return number < float(value) if kind == "below" else number > float(value)
    if kind == "in_stock":
        return looks_in_stock(text)
    if kind == "appears":
        return has_phrase(text, value)
    if kind == "disappears":
        return not has_phrase(text, value)
    return False


def _watch_key_value(kind: str, value: str) -> str:
    if kind in ("below", "above"):
        return repr(float(value) or 0.0).removesuffix(".0")
    return " ".join(value.split()).casefold() if kind in ("appears", "disappears", "condition") else value


async def fetch_page_html(url: str) -> str | None:
    """The research_web_page fetch under the same egress span; None on failure."""
    host = host_from_https_url(url)
    if not host:
        return None
    with user_egress_tool("research_web_page", declared_hosts=(host,)):
        result = await fetch_https_page_result(url, max_bytes=_MAX_HTML_CHARS)
    return result.text if result.ok and result.text != "(empty page)" else None


class WatchService:
    def __init__(
        self,
        data_dir: Path,
        *,
        fetch: Fetch | None = None,
        deliver: Deliver | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._db = get_hearth_db(data_dir)
        self._fetch = fetch
        self.deliver = deliver
        self.settings: Any = None  # the model settings, for conditions in the user's own words
        self._clock = clock
        self._cron_path = Path(data_dir).expanduser() / "nb" / "cron" / "watch_jobs.json"
        self._cron: CronService | None = None
        # Created on first use (not a numbered migration): flag off leaves hearth.db untouched.
        self._write(
            "CREATE TABLE IF NOT EXISTS page_watches (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " chat_id TEXT NOT NULL, url TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL,"
            " price INTEGER NOT NULL, interval_min INTEGER NOT NULL, content TEXT NOT NULL,"
            " met INTEGER NOT NULL, failures INTEGER NOT NULL DEFAULT 0, next_check REAL NOT NULL,"
            " schedule TEXT NOT NULL DEFAULT '',"
            " UNIQUE (chat_id, url, kind, value, price))"
        )
        with self._db.lock, self._db.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = self._rows("PRAGMA table_info(page_watches)")
            if not any(column["name"] == "schedule" for column in columns):
                conn.execute("ALTER TABLE page_watches ADD COLUMN schedule TEXT NOT NULL DEFAULT ''")

    def _write(self, sql: str, args: tuple = ()) -> None:
        with self._db.lock:
            self._db.conn.execute(sql, args)
            self._db.conn.commit()

    def _rows(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._db.lock:
            return self._db.conn.execute(sql, args).fetchall()

    def list_for_chat(self, chat_id: str) -> list[sqlite3.Row]:
        return self._rows("SELECT * FROM page_watches WHERE chat_id=? ORDER BY id", (str(chat_id),))

    def remove(self, watch_id: int) -> None:
        self._write("DELETE FROM page_watches WHERE id=?", (watch_id,))

    def set_paused(self, watch_id: int, paused: bool) -> None:
        for row in self._rows("SELECT schedule, interval_min FROM page_watches WHERE id=?", (watch_id,)):
            due = PAUSED if paused else self._next_check(row["schedule"], row["interval_min"])
            self._write("UPDATE page_watches SET next_check=? WHERE id=?", (due, watch_id))

    def reschedule(self, watch_id: int, schedule: WatchSchedule) -> None:
        self._write("UPDATE page_watches SET schedule=?, next_check=CASE WHEN next_check>=? THEN next_check ELSE ? END WHERE id=?",
                    (json.dumps(asdict(schedule)), PAUSED, schedule.next_check(self._clock()), watch_id))

    async def _read(self, url: str) -> str | None:
        try:
            if url_has_credentials(urlsplit(url)):
                return None  # A watch saved before URL validation must not replay credentials.
            html = await (self._fetch or fetch_page_html)(url.partition("#")[0])
            return (main_text(html) or None) if html else None
        except Exception as exc:  # noqa: BLE001 — a failed check, never a crash
            logger.warning("page watch fetch failed: %s", type(exc).__name__)
            return None

    async def _judge(self, url: str, words: str, before: str, text: str | None) -> Any:
        from hearth_nb.watch import plain

        today = datetime.fromtimestamp(self._clock()).strftime("%A, %B %d, %Y")
        return await plain.evaluate(self.settings, url, words, before, text, today=today)

    async def create(self, chat_id: str, args: WatchArgs, *, schedule: WatchSchedule | None = None) -> str:
        key = (str(chat_id), args.url, args.kind, int(args.number_is_price))
        value = _watch_key_value(args.kind, args.value)
        link = watch_url_label(args.url)
        what = describe(args.kind, args.value, args.number_is_price)
        stored_schedule = json.dumps(asdict(schedule)) if schedule else ""
        every = watch_cadence(stored_schedule, args.interval_minutes).replace("Every ", "every ", 1)

        def reuse() -> str | None:
            candidates = self._rows(f"SELECT id, value, schedule, interval_min FROM page_watches"
                                    f" WHERE {_SAME} ORDER BY id", key)
            match = next((row for row in candidates if _watch_key_value(args.kind, row["value"]) == value), None)
            if match is None:
                return None
            if next((r for r in self.list_for_chat(chat_id) if r["id"] == match["id"] and r["next_check"] >= PAUSED), None):
                self._db.conn.execute("UPDATE page_watches SET next_check=? WHERE id=?",  # asking again resumes a paused watch
                                      (self._next_check(match["schedule"], match["interval_min"]), match["id"]))
            cadence = every
            if schedule is None and match["schedule"]:
                cadence = watch_cadence(match["schedule"], match["interval_min"]).replace("Every ", "every ", 1)
            else:
                self._db.conn.execute(
                    "UPDATE page_watches SET interval_min=?, schedule=?,"
                    " next_check=CASE WHEN schedule<>? THEN ? ELSE next_check END WHERE id=?",
                    (args.interval_minutes, stored_schedule, stored_schedule,
                     self._next_check(stored_schedule, args.interval_minutes), match["id"]),
                )
            return f"Already watching that (#{match['id']}): {what}, checked {cadence}.\n{link}"

        with self._db.lock, self._db.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            if existing := reuse():
                return existing
        text = await self._read(args.url)
        if args.kind == "condition":
            text, judged, why = await self._judge(args.url, args.value, "", text)
            if text is None:
                return f"{why} I did not create a watch.\n{link}"
        if text is None:
            return f"I couldn't load readable text from that page, so I did not create a watch.\n{link}"
        met = judged if args.kind == "condition" else condition_met(args.kind, args.value, args.number_is_price, text)
        if met is None:
            noun = "price" if args.number_is_price else "number"
            return f"I couldn't find a {noun} on that page, so I did not create a watch.\n{link}"
        with self._db.lock, self._db.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            if existing := reuse():
                return existing  # a concurrent approval created it during the fetch
            watch_id = conn.execute(
                "INSERT INTO page_watches (chat_id, url, kind, price, value, interval_min,"
                " content, met, next_check, schedule) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (*key, args.value if args.kind in ("appears", "disappears", "condition") else value, args.interval_minutes,
                 text, int(met), self._next_check(stored_schedule, args.interval_minutes), stored_schedule),
            ).lastrowid
        reply = f"Watching (#{watch_id}) for {what}, checked {every}."
        if args.kind in ("below", "above"):
            reply += f" I read the current value as {read_number(text, price=args.number_is_price):g}."
        if met:
            reply += " That already looks true now; I'll alert you if it becomes true again."
        return f"{reply}\n{link}"

    def _next_check(self, schedule: str, interval_min: int) -> float:
        now = self._clock()
        return WatchSchedule(**json.loads(schedule)).next_check(now) if schedule else now + interval_min * 60

    async def check_due(self) -> None:
        from hearth_nb.prompts.loader import web_research_enabled_from_env

        if self.deliver is None or not web_research_enabled_from_env():
            return
        for row in self._rows("SELECT * FROM page_watches WHERE next_check<=?", (self._clock(),)):
            try:
                await self._check(row)
            except Exception as exc:  # noqa: BLE001 — state unsaved, so retried next interval
                logger.warning("page watch check failed: %s", type(exc).__name__)
                self._write(
                    "UPDATE page_watches SET next_check=? WHERE id=? AND next_check=? AND schedule=?",
                    (self._next_check(row["schedule"], row["interval_min"]), row["id"], row["next_check"], row["schedule"]),
                )

    async def _check(self, row: sqlite3.Row) -> None:
        kind, value, price = row["kind"], row["value"], bool(row["price"])
        text, judged, why = await self._read(row["url"]), None, ""
        if kind == "condition":
            text, judged, why = await self._judge(row["url"], value, redact_watch_text(row["content"]), text)
        slot = (row["id"], row["next_check"], row["schedule"])
        if not self._rows("SELECT 1 FROM page_watches WHERE id=? AND next_check=? AND schedule=?", slot):
            return  # stopped or rescheduled while fetching
        alert = ""
        content = redact_watch_text(row["content"])
        was_met, failures = row["met"], row["failures"]
        if text is not None and (met := judged if kind == "condition" else condition_met(kind, value, price, text)) is not None:
            if kind == "change":
                if text != content:
                    alert = "The page changed."
            elif met and not was_met:
                alert = f"Alert for {describe(kind, value, price)}."
                if kind in ("below", "above"):
                    alert += f" Current value: {read_number(text, price=price):g}."
            if alert and kind == "condition":
                alert += f" {why}"
            elif alert:
                # Page text is untrusted: same sanitizer as fetched pages, then secret redaction.
                excerpt = redact_secrets(page_plaintext_from_tool_payload(diff_excerpt(content, text)))
                alert = f"{alert}\n{excerpt}".rstrip()
            if kind != "condition" or alert:  # "new" is judged against the page at the start or at the last alert
                content = text
            was_met, failures = int(met), 0
        else:
            failures += 1
            if failures == _FAILURES_BEFORE_ALERT:
                alert = f"{why} I'll keep trying without repeating this." if why else (
                    f"I couldn't check this page {failures} times in a row (it did not load, or "
                    "what I watch for is unreadable). I'll keep trying without repeating this."
                )
        if alert:
            link = watch_url_label(row["url"])
            alert = redact_watch_text(sanitize_assistant_reply(alert))
            sending = self.deliver(row["chat_id"], f"Page watch #{row['id']}: {alert}\n{link}")
            quiet = active_gate()
            await (quiet.once(f"watch:{row['id']}:{row['next_check']}", sending) if quiet else sending)
        self._write(
            "UPDATE page_watches SET content=?, met=?, failures=?, next_check=?"
            " WHERE id=? AND next_check=? AND schedule=?",
            (content, was_met, failures, self._next_check(row["schedule"], row["interval_min"]), *slot),
        )
        record_outcome(self._data_dir, f"watch:{row['id']}", "failed" if failures else "update" if alert else "nothing", self._clock())

    async def start(self) -> None:
        """Same nanobot cron as reminders: one tick; due times live in ``hearth.db``."""
        if self._cron is not None:
            return
        self._cron_path.parent.mkdir(parents=True, exist_ok=True)
        cron = CronService(self._cron_path, on_job=self._on_job)
        await cron.start()
        now = int(time.time() * 1000)
        cron.register_system_job(
            CronJob(
                id="hearth-nb-page-watch",
                name="hearth-nb-page-watch",
                schedule=CronSchedule(kind="every", every_ms=_TICK_MS),
                payload=CronPayload(kind="system_event", message="nb-page-watch"),
                state=CronJobState(next_run_at_ms=now + _TICK_MS),
                created_at_ms=now,
                updated_at_ms=now,
            )
        )
        self._cron = cron

    async def stop(self) -> None:
        if self._cron is not None:
            self._cron.stop()
            self._cron = None

    async def _on_job(self, job: CronJob) -> None:
        await self.check_due()


def get_watch_service(settings: Any) -> WatchService:
    global _ACTIVE
    if _ACTIVE is None:
        _ACTIVE = WatchService(settings.data_dir)
    _ACTIVE.settings = settings
    return _ACTIVE


async def ensure_watch_delivery(settings: Any, deliver: Deliver) -> None:
    """Attach Telegram delivery and start the tick. No-op when the flag is off."""
    if not watch_page_enabled():
        return
    try:
        service = get_watch_service(settings)
        service.deliver = deliver
        await service.start()
    except Exception as exc:  # noqa: BLE001 — never break reminders or the turn
        logger.warning("page watch scheduler did not start: %s", type(exc).__name__)


async def stop_watch_cron() -> None:
    global _ACTIVE
    if _ACTIVE is not None:
        await _ACTIVE.stop()
        _ACTIVE = None
