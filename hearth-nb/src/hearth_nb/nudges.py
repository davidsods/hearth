"""Bring up a deadline or loose end once, before it matters, with a next step that needs a yes (HEA-497).

``nudge_sources`` finds what is open. This module decides when to say it: in the morning briefing when one is scheduled in
time, otherwise as one message in the daytime and outside quiet hours. Saying yes only saves a draft or sets a reminder.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from hearth_nb import nudge_sources, opportunities, research_ollama
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.reminders.runtime import default_user_timezone, get_reminder_service, nb_reminders_enabled, resolve_due_time
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.store.db import get_hearth_db

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_NUDGES_ENABLED"
Deliver = Callable[[str, str], Awaitable[None]]
clock = time.time
_TICK_S = 60
_SCAN_S = 4 * 3600
_DAYTIME = range(9, 20)
_PER_MESSAGE = 5
_WAIT_S = 86_400
_KEEP_S = 60 * 86_400
PROMISE_STEP = "Want me to remind you again tomorrow at 9:00 AM?"
_WHICH = r"(?:\s+(?:to\s+|for\s+|number\s+|#\s*)*(?P<n>[1-5]))?"
_YES = re.compile(rf"(?:yes|yes please|yeah|yep|sure|ok|okay|please do|do it|go ahead|sounds good){_WHICH}", re.I)
_NO = re.compile(rf"(?:no|no thanks|no thank you|nope|(?:ignore|dismiss|skip)(?:\s+(?:that|this|it)(?:\s+one)?)?){_WHICH}", re.I)
_POLITE = r"\s*(?:please\s+)?(?:(?:can|could|would)\s+you\s+(?:please\s+)?)?"
_OFF = re.compile(_POLITE + r"(?:stop|don['’]?t|do\s+not|no\s+more)\s+(?:send(?:ing)?\s+(?:me\s+)?)?(?:nudg(?:e|es|ing)|heads[- ]ups?)(?:\s+me)?(?:\s+any\s*more)?[\s.!]*", re.I)
_ON = re.compile(_POLITE + r"(?:you\s+can\s+)?(?:start\s+)?(?:send(?:ing)?\s+(?:me\s+)?)?nudg(?:e|es|ing)(?:\s+me)?\s+again[\s.!]*", re.I)


class _Answer(BaseModel):
    """Every field is required: qwen4 leaves out fields that have a default."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["ignore", "later", "other"]
    item: int = Field(ge=0, le=_PER_MESSAGE)
    when: str = Field(max_length=80)


def enabled() -> bool:
    return flag_env_value(FLAG)


def running() -> bool:
    """Suggestions from ``opportunities`` are sent and answered here too, with or without nudges."""
    return enabled() or opportunities.enabled()


def _now() -> datetime:
    return datetime.fromtimestamp(clock(), ZoneInfo(default_user_timezone()))


class NudgeStore:
    """status: idea (kept by ``opportunities``), open (not said yet), sent, or done (answered or ignored). ``waiting`` is its number in the last message."""

    def __init__(self, data_dir: Path) -> None:
        self._db = get_hearth_db(data_dir)
        # Created on first use, so flag off leaves hearth.db untouched.
        for sql in ("nudges (chat_id TEXT NOT NULL, key TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL, raise_s REAL NOT NULL, until_s REAL NOT NULL,"
                    " status TEXT NOT NULL DEFAULT 'open', snoozed INTEGER NOT NULL DEFAULT 0, waiting INTEGER NOT NULL DEFAULT 0, sent_s REAL NOT NULL DEFAULT 0, PRIMARY KEY (chat_id, key))",
                    "nudge_mail (id TEXT PRIMARY KEY, kind TEXT NOT NULL, day TEXT NOT NULL, name TEXT NOT NULL, read_s REAL NOT NULL)",
                    "nudge_seen (key TEXT PRIMARY KEY, first_s REAL NOT NULL)",
                    "nudges_off (chat_id TEXT PRIMARY KEY)"):
            self.write(f"CREATE TABLE IF NOT EXISTS {sql}")

    def write(self, sql: str, args: tuple = ()) -> int:
        with self._db.lock, self._db.conn as conn:
            return conn.execute(sql, args).rowcount

    def rows(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._db.lock:
            return [dict(row) for row in self._db.conn.execute(sql, args).fetchall()]

    def read_mail(self) -> dict[str, dict]:
        return {row["id"]: row for row in self.rows("SELECT * FROM nudge_mail")}

    def remember_mail(self, key: str, kind: str, day: str, name: str, now_s: float) -> None:
        self.write("INSERT OR REPLACE INTO nudge_mail VALUES (?,?,?,?,?)", (key, kind, day, name, now_s))

    def first_seen(self, keys: set[str], now_s: float) -> dict[str, float]:
        for key in keys:
            self.write("INSERT OR IGNORE INTO nudge_seen VALUES (?,?)", (key, now_s))
        return {row["key"]: row["first_s"] for row in self.rows("SELECT * FROM nudge_seen")}

    def update(self, chat: str, found: list[tuple], checked: set[str], now_s: float) -> None:
        """Add what is new. Forget what was never said and is no longer open, such as a mail that got its answer."""
        for key, kind, data, raise_s, until_s in found:
            self.write("INSERT INTO nudges (chat_id, key, kind, data, raise_s, until_s) VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                       (chat, key, kind, json.dumps(data), raise_s, until_s))
        keys = {row[0] for row in found}
        for row in self.rows("SELECT key, kind FROM nudges WHERE chat_id=? AND status='open' AND snoozed=0", (chat,)):
            if row["kind"] in checked and row["key"] not in keys:
                self.write("DELETE FROM nudges WHERE chat_id=? AND key=?", (chat, row["key"]))
        self.write("DELETE FROM nudges WHERE until_s<? AND raise_s<?", (now_s - _KEEP_S, now_s))
        self.write("DELETE FROM nudge_mail WHERE read_s<?", (now_s - _KEEP_S,))

    def due(self, chat: str, now_s: float) -> list[dict]:
        if self.rows("SELECT 1 FROM nudges_off WHERE chat_id=?", (chat,)):
            return []
        return self.rows("SELECT * FROM nudges WHERE chat_id=? AND status='open' AND raise_s<=? AND (until_s>? OR snoozed=1) ORDER BY until_s, key LIMIT ?",
                         (chat, now_s, now_s, _PER_MESSAGE))

    def waiting(self, chat: str, now_s: float) -> list[dict]:
        return self.rows("SELECT * FROM nudges WHERE chat_id=? AND waiting>0 AND status='sent' AND sent_s>? ORDER BY waiting", (chat, now_s - _WAIT_S))

    def mark_sent(self, chat: str, items: list[dict], now_s: float) -> None:
        self.forget_question(chat)
        for number, item in enumerate(items, 1):
            self.write("UPDATE nudges SET status='sent', waiting=?, sent_s=? WHERE chat_id=? AND key=?", (number, now_s, chat, item["key"]))

    def forget_question(self, chat: str) -> None:
        self.write("UPDATE nudges SET waiting=0 WHERE chat_id=?", (chat,))

    def finish(self, item: dict) -> None:
        self.write("UPDATE nudges SET status='done', waiting=0 WHERE chat_id=? AND key=?", (item["chat_id"], item["key"]))


def _reminder(item: dict, now: datetime) -> datetime | None:
    """When a reminder for this item would still help: the day before a renewal, the day itself, or tomorrow."""
    if item["kind"] in opportunities.KINDS:
        return opportunities.remind_at(item, now)
    tomorrow = (now + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    if item["kind"] in {"reply", "promise"}:
        return tomorrow
    day = datetime.combine(date.fromisoformat(json.loads(item["data"])["day"]), tomorrow.timetz())
    slots = [day - timedelta(days=1)] if item["kind"] == "renewal" else []
    return next((slot for slot in (*slots, day, day.replace(hour=17)) if slot > now), None)


def _at(when: datetime, now: datetime) -> str:
    day = {0: "today", 1: "tomorrow"}.get((when.date() - now.date()).days, f"on {when:%A, %B} {when.day}")
    return f"{day} at {when:%I:%M %p}".replace(" at 0", " at ")


def _step(item: dict, now: datetime) -> str:
    """What a yes would do: draft, remind or nothing."""
    from hearth_nb.mail.flags import nb_mail_draft_enabled

    if item["kind"] in {"return", "reply"} and nb_mail_draft_enabled():
        return "draft"
    return "remind" if nb_reminders_enabled() and _reminder(item, now) else ""


def _line(item: dict, now: datetime) -> str:
    data = json.loads(item["data"])
    if item["kind"] in opportunities.KINDS:
        return data["line"]
    if item["kind"] == "reply":
        sender = data["sender"].split("<")[0].strip(' "') or "Someone"
        return f"{sender} is still waiting for your answer to \"{data['subject']}\"."
    if item["kind"] == "promise":
        return f"Still open: {data['name']}."
    day = date.fromisoformat(data["day"])
    when = f"{day:%A, %B} {day.day}" + {0: " (today)", 1: " (tomorrow)"}.get((day - now.date()).days, "")
    return {"return": f"The return window for {data['name']} order {data.get('order_id')} closes on {when}.",
            "bill": f"Your {data['name']} bill is due on {when}.", "renewal": f"Your {data['name']} plan renews on {when}."}[item["kind"]]


def _offer(item: dict, now: datetime) -> str:
    if item["kind"] in opportunities.KINDS:
        return opportunities.offer(item, now)
    step = _step(item, now)
    if step == "draft":
        return f"Want me to draft {'the return request' if item['kind'] == 'return' else 'a reply'}? Nothing is sent."
    return f"Want me to remind you {_at(_reminder(item, now), now)}?" if step else ""


def message(items: list[dict], now: datetime) -> str:
    lines = [redact_secrets(f"{_line(item, now)} {_offer(item, now)}".strip()) for item in items]
    if len(lines) == 1:
        return lines[0]
    return "\n".join(["A few things coming up:", *(f"{n}. {line}" for n, line in enumerate(lines, 1)), 'Say "yes to 1" or "ignore 2", for example.'])


def for_briefing(data_dir: Path, chat: str) -> tuple[str, Callable[[], None]]:
    """Text to add to the morning briefing, and what to call once it was delivered."""
    if not enabled():
        return "", lambda: None
    try:
        store, now = NudgeStore(data_dir), _now()
        items = store.due(chat, now.timestamp())
        text = "\n\n" + message(items, now) if items else ""
    except Exception as exc:  # noqa: BLE001 — the briefing matters more
        logger.warning("nudges left out of the briefing: %s", type(exc).__name__)
        return "", lambda: None
    return text, lambda: store.mark_sent(chat, items, clock()) if items else None


def promise_step(chat: str) -> str:
    """The question to add to a promise reminder, only where a yes to it can be answered."""
    ready = enabled() and _SERVICE is not None and _SERVICE.chat == chat and nb_reminders_enabled()
    return f"\n\n{PROMISE_STEP}" if ready else ""


def after_follow_through(data_dir: Path, chat: str, title: str) -> None:
    """A promise reminder went out with PROMISE_STEP, so a yes to it can be answered."""
    store, now = NudgeStore(data_dir), clock()
    store.write("INSERT OR REPLACE INTO nudges (chat_id, key, kind, data, raise_s, until_s) VALUES (?,?,'promise',?,?,?)",
                (chat, f"promise-due:{now:.0f}", json.dumps({"name": title}), now, now + _WAIT_S))
    store.mark_sent(chat, [{"key": f"promise-due:{now:.0f}"}], now)


class NudgeService:
    def __init__(self, settings: Any, deliver: Deliver, *, chat: str) -> None:
        self.store = NudgeStore(settings.data_dir)
        self._settings, self._deliver, self.chat = settings, deliver, chat
        self._scan_due = 0.0
        self.task: asyncio.Task | None = None

    async def tick(self) -> None:
        now = _now()
        if enabled() and now.timestamp() >= self._scan_due and not self.store.rows("SELECT 1 FROM nudges_off WHERE chat_id=?", (self.chat,)):
            self._scan_due = now.timestamp() + _SCAN_S
            self.store.update(self.chat, *await nudge_sources.gather(self._settings, self.store, self.chat, now), now.timestamp())
        if now.hour not in _DAYTIME or self._held(now):
            return
        briefing = self._next_briefing(now)
        items = [i for i in self.store.due(self.chat, now.timestamp())
                 if (enabled() or i["kind"] in opportunities.KINDS) and (i["snoozed"] or briefing is None or briefing >= i["until_s"])]
        if not items and opportunities.enabled():
            items = opportunities.ready(self._settings.data_dir, self.chat, now)
        if not items:
            return
        self.store.mark_sent(self.chat, items, now.timestamp())  # first, so a crash can lose a nudge but never repeats it
        try:
            await self._deliver(self.chat, message(items, now))
        except Exception:
            for item in items:
                self.store.write("UPDATE nudges SET status=?, waiting=0, sent_s=0 WHERE chat_id=? AND key=?", (item["status"], self.chat, item["key"]))
            raise

    def _held(self, now: datetime) -> bool:
        """Quiet hours, or another question is waiting for a yes: a yes must never answer the wrong one."""
        from hearth_nb.channels.telegram_approvals import approval_gate_for
        from hearth_nb.quiet_hours import QuietStore, in_window, quiet_hours_enabled

        if quiet_hours_enabled() and any(in_window(w, now) for w in QuietStore(self._settings.data_dir).windows(self.chat)):
            return True
        return approval_gate_for(self._settings).has_pending(self.chat)

    def _next_briefing(self, now: datetime) -> float | None:
        from hearth_nb.briefing.runtime import get_briefing_service, nb_briefing_enabled

        service = get_briefing_service(self._settings) if nb_briefing_enabled() else None
        sched = service.store.get() if service else None
        if sched is None or not sched.enabled or sched.chat_id != self.chat:
            return None
        local = now.astimezone(ZoneInfo(sched.tz))
        at = local.replace(hour=sched.hour, minute=sched.minute, second=0, microsecond=0)
        return (at if at > local else at + timedelta(days=1)).timestamp()


_SERVICE: NudgeService | None = None


def ensure_nudges(settings: Any, deliver: Deliver) -> None:
    """Start the checks for the owner's private chat. No-op when the flag is off; never raises."""
    global _SERVICE
    if not running() or _SERVICE is not None:
        return
    from hearth_nb.traces_cli import telegram_owner_chat_id

    async def loop(service: NudgeService) -> None:
        while True:
            await asyncio.sleep(_TICK_S)
            try:
                await service.tick()
            except Exception as exc:  # noqa: BLE001 — keep checking
                logger.warning("nudge check failed: %s", type(exc).__name__)

    try:
        owner = telegram_owner_chat_id(settings)
        if owner is None or owner <= 0:
            return
        _SERVICE = NudgeService(settings, deliver, chat=str(owner))
        _SERVICE.task = asyncio.create_task(loop(_SERVICE))
    except Exception as exc:  # noqa: BLE001 — never break reminders or the turn
        logger.warning("nudges did not start: %s", type(exc).__name__)


def stop_nudges() -> None:
    global _SERVICE
    if _SERVICE is not None and _SERVICE.task is not None:
        _SERVICE.task.cancel()
    _SERVICE = None


def turn_should_run(ctx: Any) -> bool:
    from hearth_nb.memory.bootstrap import private_owner_turn

    if not running() or not private_owner_turn(ctx):
        return False
    text = ctx.user_text or ""
    return bool(opportunities.asked(text) or _OFF.fullmatch(text) or _ON.fullmatch(text) or NudgeStore(ctx.settings.data_dir).waiting(str(ctx.chat_id), clock()))


async def handle_turn(ctx: Any) -> str | None:
    store, chat, now, text = NudgeStore(ctx.settings.data_dir), str(ctx.chat_id), _now(), " ".join((ctx.user_text or "").split())
    items = store.waiting(chat, now.timestamp())
    store.forget_question(chat)  # anything but an answer ends the question for good
    if opportunities.asked(text):
        return opportunities.answer(ctx.settings.data_dir, chat, text, now)
    if _OFF.fullmatch(text):
        store.write("INSERT OR IGNORE INTO nudges_off VALUES (?)", (chat,))
        return "OK. I won't bring up deadlines and loose ends any more. Say \"nudge me again\" if you change your mind."
    if _ON.fullmatch(text):
        store.write("DELETE FROM nudges_off WHERE chat_id=?", (chat,))
        return "OK. I'll bring up deadlines and loose ends before they matter."
    if ctx.approval_gate is not None and ctx.approval_gate.has_pending(chat):
        return None
    said, when = text.strip(" .!").replace(",", ""), ""
    yes, no = _YES.fullmatch(said), _NO.fullmatch(said)
    if yes or no:
        number = int((yes or no)["n"] or 0)
    elif len(text) > 120:
        return None
    else:
        answer = await _read_answer(ctx.settings, items, text, now)
        if answer is None or answer.action == "other":
            return None
        number, when = answer.item, answer.when.strip() if answer.action == "later" else ""
        if answer.action == "later" and (not when or when.casefold() not in text.casefold()):
            return _ask_again(store, chat, items, "When should I bring it up again? For example, \"remind me Friday\" or \"tomorrow at 5 pm\".")
    if number > len(items) or (not number and len(items) > 1):
        return _ask_again(store, chat, items, f"Which one? Say it with its number, 1 to {len(items)}.")
    item = items[max(number, 1) - 1]
    if when:
        return _later(store, chat, items, item, when, now)
    if yes:
        reply = await _do(ctx, item, now)
        store.finish(item)
        return reply
    store.finish(item)
    if no and item["kind"] in opportunities.KINDS:  # "I already did that" closes the item, not the whole kind
        opportunities.dismiss(ctx.settings.data_dir, chat, item["kind"])
        return "OK. I won't suggest that kind of thing again."
    return "OK. I won't bring that up again."


def _ask_again(store: NudgeStore, chat: str, items: list[dict], question: str) -> str:
    store.mark_sent(chat, items, clock())
    return question


async def _read_answer(settings: Any, items: list[dict], text: str, now: datetime) -> _Answer | None:
    listing = "\n".join(f"{n}. {_line(item, now)}" for n, item in enumerate(items, 1))
    return await research_ollama.ollama_json_chat(
        settings, timeout_seconds=20, schema=_Answer.model_json_schema(), model_cls=_Answer,
        system=(
            "An assistant just reminded its user about the numbered items. Read the user's next message. action is ignore when they want to hear no "
            "more about an item or say it is already handled. action is later when they want to hear about it again at another time. action is other for anything else, "
            "such as a new question or a request about something different. item is the number they mean, or 0 when they don't say. when copies "
            "the exact words for the time, such as 'Friday' or 'tomorrow at 5 pm', only for later; otherwise leave it empty."),
        user=f"Items:\n{listing}\n\nMessage: {text}")


def _later(store: NudgeStore, chat: str, items: list[dict], item: dict, when: str, now: datetime) -> str:
    from hearth_nb.follow_through import _due

    phrase = re.sub(r"^(?:on|until)\s+", "", when.casefold().strip(" .!"))
    due = _due(phrase, now.timestamp(), now.tzinfo) or _due(f"{phrase} at 9 am", now.timestamp(), now.tzinfo)  # type: ignore[arg-type]
    if due is None:
        return _ask_again(store, chat, items, "I couldn't work out that time. When should I bring it up again? For example, Friday or tomorrow at 5 pm.")
    store.write("UPDATE nudges SET status='open', snoozed=1, waiting=0, raise_s=? WHERE chat_id=? AND key=?", (due / 1000, chat, item["key"]))
    return f"OK. I'll bring it up again {_at(datetime.fromtimestamp(due / 1000, now.tzinfo), now)}."


async def _do(ctx: Any, item: dict, now: datetime) -> str:
    """Only after a yes. Drafts stay in Mail for the user to send."""
    from hearth_nb.mail import needs_reply, order_drafts
    from hearth_nb.mail.drafts import draft_for_message

    if item["kind"] in opportunities.KINDS and (reply := await opportunities.do(ctx, item, now)) is not None:
        return reply
    data, step = json.loads(item["data"]), _step(item, now)
    if step == "draft" and item["kind"] == "return":
        return await to_thread_with_context(order_drafts.handle_order_draft, order_drafts.OrderDraftRequest("return", data["order_id"].upper()), tools=[])
    if step == "draft":
        return await to_thread_with_context(draft_for_message, ctx.settings.data_dir, item["chat_id"], data, needs_reply.TEMPLATE.format(subject=data["subject"][:80]))
    when, service = _reminder(item, now), get_reminder_service(ctx.settings)
    if step != "remind" or when is None or service is None:
        return "There's nothing I can do for that one from here, so nothing was changed."
    due = resolve_due_time(user_text="", due_iso=when.isoformat(), tz_name=str(now.tzinfo))
    return (await service.create(chat_id=item["chat_id"], source_message_id=f"nudge:{item['chat_id']}:{item['key']}:{when.isoformat()}",
                                 text=_line(item, now).rstrip("."), due=due, tz=str(now.tzinfo)))[1]  # type: ignore[arg-type]
