"""Deterministic scheduled-task turns: create and remove ask first, list reads (HEA-336 slice 2)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb import scheduled_tasks as st
from hearth_nb.approvals import ImpactTag, current_approval_user_id
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.schedule import ParsedJob, ScheduleClarify, parse_scheduled_request
from hearth_nb.scheduled_tasks.store import ScheduledJob
from hearth_nb.scheduled_tasks.summary import describe_job, scheduled_task_approval_summary

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate

_LIST = re.compile(
    r"\b(?:what(?:'s|\s+is|\s+do\s+i\s+have|\s+have\s+i\s+got)?\s+(?:i\s+)?(?:have\s+)?scheduled"
    r"|(?:list|show)\s+(?:me\s+)?(?:my\s+|all\s+my\s+)?scheduled\s+(?:tasks|jobs|requests))\b",
    re.I,
)
_STOP = re.compile(
    r"^\s*(?:please\s+)?(?:stop|cancel|remove|delete|turn\s+off)\s+(?:my\s+|the\s+|that\s+)?(?P<what>.+?)\s*[.!?]*\s*$",
    re.I,
)
_EVERY = re.compile(r"^\s*(?:every|each)\b", re.I)
_FILLER = frozenset({"scheduled", "task", "tasks", "job", "jobs", "request", "requests", "one", "all", "everything"})
_MSG_NOT_READY = "I can't run scheduled tasks yet, so I did not save anything."
_MSG_UNAVAILABLE = "I can't hold an approval for that right now. I did not change anything."


def scheduled_turn_should_run(user_text: str) -> bool:
    if not st.scheduled_tasks_enabled():
        return False
    text = user_text or ""
    return bool(_EVERY.match(text) or _LIST.search(text) or _STOP.match(text))


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", text.lower())}


def _matches(token: str, words: set[str]) -> bool:
    return any(w.startswith(token[:5]) or token.startswith(w[:5]) for w in words)


def find_jobs_for_stop(what: str, jobs: list[ScheduledJob]) -> list[ScheduledJob]:
    """Jobs the user's words point at; broadest match wins, empty when nothing matches."""
    tokens = _words(what) - _FILLER
    if not tokens:
        return list(jobs) if re.search(r"\b(?:scheduled|tasks?|jobs?|everything)\b", what, re.I) else []
    scored = [
        (sum(_matches(t, _words(f"{j.request_text} {j.schedule_text}")) for t in tokens), j) for j in jobs
    ]
    best = max((s for s, _ in scored), default=0)
    return [j for s, j in scored if best > 0 and s == best]


def format_job_list(jobs: list[ScheduledJob]) -> str:
    if not jobs:
        return "You don't have anything scheduled."
    lines = [f"{i}. {describe_job(j.schedule_text, j.request_text)}" for i, j in enumerate(jobs, 1)]
    return "Here's what you have scheduled:\n" + "\n".join(lines)


def _request(gate: "ApprovalGate", chat_id: str, user_id: str | None, tool: str, impact: ImpactTag, args: dict) -> str:
    if not getattr(gate, "_persisted", False):
        return _MSG_UNAVAILABLE
    payload = {**args, "_hearth_chat_id": str(chat_id)}
    return gate.request(
        str(chat_id),
        action_type=tool,
        impact=impact,
        summary=scheduled_task_approval_summary(tool, args),
        payload=payload,
        user_id=str(user_id or current_approval_user_id(chat_id)),
    )


def handle_scheduled_task_turn(
    user_text: str,
    *,
    chat_id: str,
    data_dir: Path,
    approval_gate: "ApprovalGate | None",
    user_id: str | None = None,
) -> str | None:
    if not scheduled_turn_should_run(user_text):
        return None
    if _LIST.search(user_text):
        return format_job_list(open_store(data_dir).list_for_chat(str(chat_id)))
    if _EVERY.match(user_text):
        from hearth_nb.reminders.runtime import default_user_timezone

        parsed = parse_scheduled_request(user_text, default_user_timezone())
        if parsed is None:
            return None
        if isinstance(parsed, ScheduleClarify):
            return parsed.question
        assert isinstance(parsed, ParsedJob)
        if not st.runner_ready():
            return _MSG_NOT_READY
        if approval_gate is None:
            return _MSG_UNAVAILABLE
        return _request(approval_gate, chat_id, user_id, "schedule_task", ImpactTag.OUTBOUND, {"text": user_text})
    stop = _STOP.match(user_text)
    if stop is None:
        return None
    jobs = open_store(data_dir).list_for_chat(str(chat_id))
    hits = find_jobs_for_stop(stop["what"], jobs)
    if not hits:
        return None  # not about a scheduled task: let other handlers (briefing, reminders) answer
    if len(hits) > 1:
        return format_job_list(hits) + "\nWhich one should I stop? Say it again with more detail."
    if approval_gate is None:
        return _MSG_UNAVAILABLE
    return _request(approval_gate, chat_id, user_id, "unschedule_task", ImpactTag.DESTRUCTIVE, {"job_id": hits[0].id})
