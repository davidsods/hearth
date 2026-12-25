"""HEA-56: user-taught routines, stored as approval-gated SKILL.md skills.

A routine is a fixed schema (trigger or schedule plus one allow-listed tool),
never a free-form prompt, so it cannot widen what Hearth may do.
"""

from __future__ import annotations

import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from nanobot.cron.service import CronService
from nanobot.cron.types import CronJob, CronJobState, CronPayload, CronSchedule
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hearth_nb.action_journal import record_list_add
from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.flags import flag_env_value
from hearth_nb.lists.runtime import get_lists_store, nb_lists_enabled
from hearth_nb.reminders.runtime import SQLiteReminderStore, default_user_timezone, nb_reminders_enabled
from hearth_nb.skills.loader import skill_runtime_for_data_dir, skills_enabled_from_env
from hearth_nb.skills.registry import SkillRecord, SkillRegistry, SkillStatus, slugify_skill_id
from hearth_nb.store.db import resolve_hearth_db_path

ROUTINE = "routine"
_MAX_DELIVERY_ATTEMPTS = 3
_TOOLS: dict[str, Callable[[], bool]] = {"list_reminders": nb_reminders_enabled, "add_to_list": nb_lists_enabled}
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_PROPOSAL_PREFIX = re.compile(r"^(?:teach (?:yourself|hearth) a routine|make a routine|new routine): *", re.I)
_PROPOSAL_SUFFIX = re.compile(r"(?:\. (?:make (?:that|it|this) a routine|enable it|turn it on|save it))+\Z", re.I)
_SCHEDULE = re.compile(
    rf"every (?P<day>day|{'|'.join(_DAYS)})(?: at (?P<h>\d{{1,2}})(?::(?P<m>\d\d))? ?(?P<ap>am|pm)?)?,? (?P<action>.+)",
    re.I,
)
_TRIGGER = re.compile(r"when(?:ever)? i say [\"'“‘]?(?P<phrase>\w[\w \-]{0,39}?)[\"'”’]?,? (?P<action>(?:log|send|email|text|message|post|delete|clear|remove|run|buy|order|call|search|open)\b.*)", re.I)
_SUMMARY = re.compile(r"(?:summari[sz]e|list|show me|send me|give me) (?:my |the )?(?:(?:this )?week'?s )?reminders(?: for the week)?", re.I)
_BLOCKED = re.compile(r"(?:send|email|text|message|post|delete|clear|remove|run|buy|order|call|search|open|log)\b", re.I)
_LOG = re.compile(
    rf"log (?:it|that)(?: as (?:a|an|my)(?: (?!(?:and|or|then) {_BLOCKED.pattern})\w+(?:-\w+)*){{1,4}})?",
    re.I,
)
_LIST = re.compile(r"(?:(?:list|show)(?: me)? my|what are my) routines|what routines do i have", re.I)
_HISTORY = re.compile(r"(?:show )?(?:my )?routine (?:log|history|runs)|what did my routines do", re.I)
_MANAGE = re.compile(
    r"(?P<verb>disable|turn off|pause|enable|turn on|resume|delete|remove|forget|run)"
    r" (?:the |my )?(?P<name>.+?) (?P<noun>routine|skill)", re.I
)


def routines_enabled() -> bool:
    return flag_env_value("HEARTH_NB_ROUTINES_ENABLED") and skills_enabled_from_env()


class RoutineSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    chat_id: str
    tool: str
    phrase: str | None = None
    weekday: int | None = Field(default=None, ge=0, le=6)
    hour: int | None = Field(default=None, ge=0, le=23)
    minute: int = Field(default=0, ge=0, le=59)


class Routines:
    def __init__(self, data_dir: Path, now: Callable[[], datetime] | None = None) -> None:
        self.skills: SkillRegistry = skill_runtime_for_data_dir(data_dir).registry
        self._db_path = resolve_hearth_db_path(data_dir)
        self._now = now or (lambda: datetime.now(timezone.utc))
        with self.skills._lock, self.skills._conn:  # noqa: SLF001
            conn = self.skills._conn  # noqa: SLF001
            conn.execute(
                "CREATE TABLE IF NOT EXISTS routine_runs (skill_id TEXT, run_key TEXT, chat_id TEXT,"
                " ran_at TEXT, ok INTEGER, summary TEXT, delivery_state TEXT,"
                " delivery_attempts INTEGER NOT NULL DEFAULT 0, action_ok INTEGER,"
                " PRIMARY KEY (skill_id, run_key))"
            )
            if "delivery_state" not in {row[1] for row in conn.execute("PRAGMA table_info(routine_runs)")}:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("ALTER TABLE routine_runs ADD COLUMN delivery_state TEXT")
                conn.execute("ALTER TABLE routine_runs ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE routine_runs ADD COLUMN action_ok INTEGER")
                # Legacy cron rows marked delivery failures with a suffix on the body.
                conn.execute(
                    "UPDATE routine_runs SET delivery_state='failed', delivery_attempts=1,"
                    " action_ok=summary GLOB '*: [0-9]* reminder(s) due in the next 7 days.*',"
                    " summary=substr(summary, 1, length(summary) - length(' (not delivered)'))"
                    " WHERE run_key LIKE 'date:%' AND ok=0 AND summary LIKE '% (not delivered)'"
                )

    def _sql(self, query: str, args: tuple[Any, ...] = ()) -> list[Any]:
        with self.skills._lock:  # noqa: SLF001
            rows = self.skills._conn.execute(query, args).fetchall()  # noqa: SLF001
            self.skills._conn.commit()  # noqa: SLF001
        return rows

    def _stored_spec(self, rec: SkillRecord) -> RoutineSpec | None:
        if rec.proposed_by != ROUTINE:
            return None
        try:
            return RoutineSpec.model_validate_json(rec.instructions_md.rsplit("\n", 1)[-1])
        except ValidationError:
            return None

    def _spec(self, rec: SkillRecord) -> RoutineSpec | None:
        stored = self._stored_spec(rec)
        if stored is None or rec.status != SkillStatus.ENABLED:
            return None
        try:
            approved = self.skills.invoke_instructions(rec.skill_id)
            spec = RoutineSpec.model_validate_json(approved.rsplit("\n", 1)[-1])
        except (KeyError, ValueError):
            return None
        return spec if spec == stored else None

    def _mine(self, chat_id: str) -> list[tuple[SkillRecord, RoutineSpec]]:
        return [
            (r, spec) for r in self.skills.list_all()
            if (spec := self._stored_spec(r)) and spec.chat_id == chat_id
        ]

    def propose(self, spec: RoutineSpec, name: str, plain: str, gate: ApprovalGate) -> str:
        sid = slugify_skill_id(name)
        body = f"{plain}\n\n{spec.model_dump_json()}"
        old = self.skills.get(sid)
        if old:
            owner = self._stored_spec(old)
            if owner is None or owner.chat_id != spec.chat_id:
                return "I couldn't save this routine. Choose a different routine name."
        if old and old.status == SkillStatus.ENABLED and not self.skills.skill_needs_reapproval(sid):
            same = old.instructions_md == body
            return f"The {old.name} routine is already {'on' if same else 'set up differently; delete it first'}."
        if old:  # declined draft or disabled routine: start over with a fresh yes
            self.remove(sid)
        self.skills.create_draft(name=name, description=plain, instructions_md=body, skill_id=sid, proposed_by=ROUTINE)
        prompt = gate.request(
            spec.chat_id,
            action_type="skill_enable",
            impact=ImpactTag.BEHAVIOR,
            summary=f"turn on the routine '{name}'. {plain}",
            payload={"skill_id": sid, "name": name},
        )
        return prompt

    def remove(self, sid: str) -> None:
        with self.skills._lock, self.skills._conn:  # noqa: SLF001
            conn = self.skills._conn  # noqa: SLF001
            conn.execute("DELETE FROM skills WHERE id=?", (sid,))
            conn.execute("DELETE FROM skill_allowlist WHERE id=?", (sid,))
            conn.execute("DELETE FROM routine_runs WHERE skill_id=?", (sid,))
        shutil.rmtree(self.skills.skills_root / sid, ignore_errors=True)

    def run(self, rec: SkillRecord, spec: RoutineSpec, run_key: str, *, scheduled: bool = False) -> str:
        done = self._sql(
            "SELECT summary FROM routine_runs WHERE skill_id=? AND run_key=? AND chat_id=? AND ok=1",
            (rec.skill_id, run_key, spec.chat_id),
        )
        if done:
            return str(done[0][0])
        ok = 0
        now = self._now().astimezone(timezone.utc)
        local = now.astimezone(ZoneInfo(default_user_timezone()))
        try:
            if spec.tool not in _TOOLS or not _TOOLS[spec.tool]():
                text = f"blocked. The tool {spec.tool} isn't allowed or is switched off, so nothing was done."
            elif spec.tool == "list_reminders":
                end = now + timedelta(days=7)
                due = [
                    f"- {sanitize_document_text(r.text) or '[item]'}"
                    for r in SQLiteReminderStore(self._db_path).list_for_chat(spec.chat_id)
                    if now <= datetime.fromisoformat(r.due_at_utc) <= end
                ]
                ok, text = 1, "\n".join([f"{len(due)} reminder(s) due in the next 7 days.", *due])
            else:
                item, label = f"{spec.phrase} {local:%Y-%m-%d %H:%M:%S}", f"{spec.phrase} log"
                added, _ = get_lists_store().add_items(chat_id=spec.chat_id, list_name=label, items=[item])
                if added:
                    record_list_add(chat_id=spec.chat_id, list_name=label, items=[item], source_message_id=run_key)
                ok, text = 1, f"added '{item}' to your {label} list." if added else f"nothing new for your {label} list."
        except Exception as exc:  # report honestly; never claim success
            text = f"failed ({type(exc).__name__}). I couldn't finish it."
        summary = f"Routine '{rec.name}': {text}"
        conflict = " WHERE routine_runs.chat_id<>excluded.chat_id" if scheduled else ""
        self._sql(
            "INSERT INTO routine_runs"
            " (skill_id, run_key, chat_id, ran_at, ok, summary, delivery_state, action_ok) VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT(skill_id, run_key) DO UPDATE SET chat_id=excluded.chat_id, ran_at=excluded.ran_at,"
            " ok=excluded.ok, summary=excluded.summary, delivery_state=excluded.delivery_state,"
            " delivery_attempts=0, action_ok=excluded.action_ok" + conflict,
            (rec.skill_id, run_key, spec.chat_id, local.isoformat(timespec="seconds"),
             0 if scheduled else ok, summary, "pending" if scheduled else None, ok),
        )
        return summary

    def reply(self, text: str, *, chat_id: str, gate: ApprovalGate | None, message_id: str | None) -> str | None:
        """Fixed-phrase routing; None means the message is not about routines."""
        msg = " ".join((text or "").split()).rstrip(".!?")
        spoken = msg.casefold().strip("\"'")
        for rec, stored in self._mine(chat_id):
            if stored.phrase and stored.phrase.casefold() == spoken and (spec := self._spec(rec)):
                return self.run(rec, spec, message_id or f"turn:{time.time_ns()}")
        if _LIST.fullmatch(msg):
            return self._manage("list", "", chat_id=chat_id)
        if _HISTORY.fullmatch(msg):
            runs = self._sql(
                "SELECT ran_at, summary || CASE delivery_state"
                " WHEN 'failed' THEN ' (not delivered)' WHEN 'sending' THEN ' (delivery unconfirmed)'"
                " WHEN 'pending' THEN ' (delivery pending)' ELSE '' END"
                " FROM routine_runs WHERE chat_id=? ORDER BY ran_at DESC LIMIT 10", (chat_id,),
            )
            return "\n".join(f"{r[0]} {r[1]}" for r in runs) or "No routine has run yet."
        if m := _MANAGE.fullmatch(msg):
            return self._manage(
                m["verb"].lower(), m["name"], noun=m["noun"].lower(), chat_id=chat_id, message_id=message_id
            )
        proposal = _PROPOSAL_SUFFIX.sub("", _PROPOSAL_PREFIX.sub("", msg))
        scheduled, trigger = _SCHEDULE.fullmatch(proposal), _TRIGGER.fullmatch(proposal)
        match = scheduled or trigger
        if match is None:
            return None
        action = re.sub(r"^(?:please )?(?:do )?", "", match["action"], flags=re.I)
        if scheduled and _SUMMARY.fullmatch(action):
            tool = "list_reminders"
        elif trigger and _LOG.fullmatch(action):
            tool = "add_to_list"
        elif _BLOCKED.match(action) or (scheduled and match["action"].lower().startswith("do ")):
            return (
                "I can't set that up. A routine can only summarize your reminders on a schedule, "
                "or log a phrase to a list when you say it. Nothing was saved."
            )
        else:
            return None
        if not _TOOLS[tool]():
            return f"I can't set that up because {tool} is switched off. Nothing was saved."
        if gate is None:
            return "I can't ask for your approval here, so nothing was saved."
        if trigger:
            phrase = trigger["phrase"].strip().lower()
            if phrase in {"yes", "no", "ok", "stop", "cancel"}:
                return f"'{phrase}' is reserved for approvals, so pick another word. Nothing was saved."
            spec = RoutineSpec(chat_id=chat_id, tool=tool, phrase=phrase)
            name, plain = f"{phrase} log", f"When you say '{phrase}', I'll add a dated entry to your {phrase} log list."
        else:
            hour, minute = int(match["h"] or 9), int(match["m"] or 0)
            if ap := (match["ap"] or "").lower():
                hour = hour % 12 + (12 if ap == "pm" else 0) if 1 <= hour <= 12 else 99
            if hour > 23 or minute > 59:
                return "I didn't understand that time. Nothing was saved."
            day = match["day"].lower()
            weekday = None if day == "day" else _DAYS.index(day)
            spec = RoutineSpec(chat_id=chat_id, tool=tool, weekday=weekday, hour=hour, minute=minute)
            name = f"{'daily' if weekday is None else day} reminders summary"
            plain = f"Every {day} at {hour:02d}:{minute:02d} I'll send you the reminders due in the next 7 days."
        return self.propose(spec, name, plain, gate)

    def _manage(
        self, verb: str, wanted: str, *, chat_id: str, noun: str = "routine", message_id: str | None = None
    ) -> str | None:
        owned = [rec for rec, _ in self._mine(chat_id)]
        if verb == "list":
            lines = [
                f"- {r.name} ({'on' if self._spec(r) else 'off'}) {r.description}"
                for r in owned if r.status != SkillStatus.DRAFT
            ]
            return "\n".join(["Your routines:", *lines]) if lines else "You have no routines or skills to manage here yet."
        rec = next(
            (r for r in owned if wanted.casefold() in (r.name.casefold(), r.skill_id, r.name.casefold().removesuffix(" log"))),
            None,
        )
        if rec is None:
            # "skill" may mean an ordinary skill, so leave it to normal skill handling.
            return f"I can't find a routine called {wanted}." if noun == "routine" else None
        if verb == "run":
            if spec := self._spec(rec):
                return self.run(rec, spec, message_id or f"turn:{time.time_ns()}")
            return f"The {rec.name} routine needs to be turned on before I can run it."
        if verb in ("enable", "turn on", "resume"):
            if self._spec(rec):
                return f"The {rec.name} routine is already on."
            if rec.enabled_at and rec.status == SkillStatus.DISABLED:
                try:
                    self.skills._verify_skill_allowlist(rec.skill_id)  # noqa: SLF001
                except ValueError:
                    pass
                else:
                    self._sql(
                        "UPDATE skills SET status='enabled', enabled_at=? WHERE id=?",
                        (self._now().isoformat(), rec.skill_id),
                    )
                    return f"Turned on {rec.name}."
            return f"Set up the {rec.name} routine again so I can ask for your approval."
        if verb in ("delete", "remove", "forget"):
            self.remove(rec.skill_id)
            # State wording: action_verify has no tool record to back a "Deleted" claim here.
            return f"{rec.name} is now gone from your routines."
        if verb in ("disable", "turn off", "pause"):
            self._sql("UPDATE skills SET status='disabled' WHERE id=?", (rec.skill_id,))
            return f"Turned off {rec.name}."
        raise ValueError(f"Unknown routine management verb: {verb}")

    async def run_due(self, deliver: Callable[[str, str], Awaitable[None]]) -> None:
        local = self._now().astimezone(ZoneInfo(default_user_timezone()))
        for rec in self.skills.list_enabled():
            spec = self._spec(rec)
            if spec is None or spec.hour is None:
                continue
            due = local.replace(hour=spec.hour, minute=spec.minute, second=0, microsecond=0)
            if due > local:
                due -= timedelta(days=1)
            # Two-hour catch-up after a restart; never fire for a time before approval.
            if (
                spec.weekday not in (None, due.weekday())
                or not due <= local <= due + timedelta(hours=2)
                or rec.enabled_at is None
                or datetime.fromisoformat(rec.enabled_at) > due
            ):
                continue
            run_id = (rec.skill_id, f"date:{due.date()}", spec.chat_id)
            where = " WHERE skill_id=? AND run_key=? AND chat_id=?"
            if not self._sql("SELECT 1 FROM routine_runs" + where, run_id):
                self.run(rec, spec, run_id[1], scheduled=True)
            # Persist the claim before sending. An interrupted send has an unknown
            # outcome, so only a reported delivery failure is eligible for retry.
            claimed = self._sql(
                "UPDATE routine_runs SET delivery_state='sending', delivery_attempts=delivery_attempts+1"
                + where + " AND delivery_state IN ('pending', 'failed') AND delivery_attempts<?"
                " RETURNING summary",
                (*run_id, _MAX_DELIVERY_ATTEMPTS),
            )
            if not claimed:
                continue
            try:
                await deliver(spec.chat_id, claimed[0][0])
            except Exception:
                self._sql("UPDATE routine_runs SET delivery_state='failed'" + where, run_id)
            else:
                self._sql("UPDATE routine_runs SET delivery_state='delivered', ok=action_ok" + where, run_id)


_CRON: CronService | None = None


async def start_routine_cron(settings: Any, deliver: Callable[[str, str], Awaitable[None]]) -> None:
    global _CRON
    if not routines_enabled() or _CRON is not None:
        return
    routines = Routines(settings.data_dir)
    from hearth_nb.quiet_hours import active_gate

    if quiet := active_gate():
        deliver = quiet.wrap(deliver)

    async def _tick(_job: CronJob) -> None:
        await routines.run_due(deliver)

    _CRON = CronService(settings.data_dir / "nb" / "cron" / "routine_jobs.json", on_job=_tick)
    await _CRON.start()
    now = int(time.time() * 1000)
    _CRON.register_system_job(
        CronJob(
            id="hearth-routines",
            name="hearth-routines",
            schedule=CronSchedule(kind="every", every_ms=60_000),
            payload=CronPayload(kind="system_event", message="routines"),
            state=CronJobState(next_run_at_ms=now),
            created_at_ms=now,
            updated_at_ms=now,
        )
    )


async def stop_routine_cron() -> None:
    global _CRON
    if _CRON is not None:
        _CRON.stop()
        _CRON = None
