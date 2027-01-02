"""Route calendar-style page checks to the watch service through a persisted approval."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.flags import flag_env_value
from hearth_nb.prompts.loader import web_research_enabled_from_env
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.reply_prompt_guard import SAFE_SYSTEM_PROMPT_LEAK_REPLY, block_system_prompt_leak_reply
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.scheduled_tasks import ParsedJob, scheduled_tasks_enabled
from hearth_nb.watch.privacy import redact_watch_text, watch_url_label
from hearth_nb.watch.service import WatchArgs, WatchSchedule, describe, get_watch_service, watch_page_enabled
from hearth_nb.watch.turn import parse_scheduled_watch, validate_watch_args

ACTION = "schedule_page_watch"
_INVALID_PLAN = "I couldn't read that page-watch plan, so I did not save a watch."


def _enabled() -> bool:
    return flag_env_value("HEARTH_NB_SCHEDULED_PAGE_WATCH_ENABLED")


def scheduled_watch_request(text: str) -> tuple[ParsedJob, dict[str, Any]] | str | None:
    return parse_scheduled_watch(text, default_user_timezone) if _enabled() else None


def _unavailable(*, plain: bool = False) -> str | None:
    if plain:  # HEA-494: a condition in the user's own words, on a simple interval
        from hearth_nb.watch.plain import plain_watch_enabled

        if not (watch_page_enabled() and plain_watch_enabled() and web_research_enabled_from_env()):
            return "I can't watch pages right now, so I did not create a watch."
        return None
    if not _enabled() or not scheduled_tasks_enabled() or not watch_page_enabled():
        return "Scheduled page watches are disabled, so I did not save a watch."
    if not web_research_enabled_from_env():
        return "Web research is disabled, so I can't watch pages."
    return None


def _safe_reply(reply: str) -> str:
    return block_system_prompt_leak_reply(redact_watch_text(sanitize_assistant_reply(reply)))


def _validate_args(args: dict[str, Any]) -> WatchArgs | str:
    if (
        isinstance(args, dict)
        and args.get("kind") in ("appears", "disappears")
        and isinstance(value := args.get("value"), str)
    ):
        args = {**args, "value": redact_watch_text(value)}
    return validate_watch_args(args)


def _read_plan(payload: dict[str, Any]) -> tuple[WatchArgs, WatchSchedule | None] | str:
    try:
        args = _validate_args(payload["watch"])
        schedule = WatchSchedule(**payload["schedule"]) if payload["schedule"] is not None else None
    except (KeyError, TypeError):
        return _INVALID_PLAN
    return args if isinstance(args, str) else (args, schedule)


def scheduled_watch_summary(payload: dict[str, Any]) -> str:
    plan = _read_plan(payload)
    if isinstance(plan, str):
        return plan
    args, schedule = plan
    what = describe(args.kind, args.value, args.number_is_price)
    if schedule is None:
        return _safe_reply(
            f"Watch this page for {what}, checked every {args.interval_minutes} minutes. "
            f"I'll only read the page and message you here.\n{watch_url_label(args.url)}"
        )
    return _safe_reply(
        f"Set up a page watch for {what}.\n"
        f"{schedule.label} ({schedule.tz})\n{watch_url_label(args.url)}\n"
        "I'll notify you in this chat when that condition becomes true."
    )


def register_scheduled_watch_executor(gate: ApprovalGate, settings: Any) -> None:
    from hearth_nb.scheduled_tasks.guard import scheduled_run_active
    from hearth_nb.tools.gated import run_async_approval

    async def execute(payload: dict[str, Any]) -> str:
        if scheduled_run_active():
            return "A scheduled run cannot approve a page watch."
        plan = _read_plan(payload)
        if unavailable := _unavailable(plain=not isinstance(plan, str) and plan[1] is None):
            return unavailable
        if isinstance(plan, str):
            return plan
        args, schedule = plan
        outcome = await get_watch_service(settings).create(payload["_hearth_chat_id"], args, schedule=schedule)
        return _safe_reply(outcome)

    gate.register_executor(ACTION, lambda payload: run_async_approval(execute(payload)))


def request_scheduled_watch(
    request: tuple[ParsedJob, dict[str, Any]] | str,
    *, settings: Any, gate: ApprovalGate | None, chat_id: str, user_id: str | None,
) -> str:
    if isinstance(request, str):
        return request
    if unavailable := _unavailable():
        return unavailable
    parsed, args = request
    validated = _validate_args(args)
    if isinstance(validated, str):
        return validated
    if gate is None or not gate._persisted or not user_id:
        return "I can't hold an approval for this page watch. I did not save anything."
    schedule = WatchSchedule(parsed.cron_expr, parsed.tz, parsed.schedule_text)
    return ask_to_watch(validated, schedule, settings=settings, gate=gate, chat_id=chat_id, user_id=user_id)


def ask_to_watch(
    args: WatchArgs, schedule: WatchSchedule | None, *, settings: Any, gate: ApprovalGate, chat_id: str, user_id: str,
) -> str:
    register_scheduled_watch_executor(gate, settings)
    payload = {"watch": args.model_dump(), "schedule": asdict(schedule) if schedule else None}
    summary = scheduled_watch_summary(payload)
    if summary == SAFE_SYSTEM_PROMPT_LEAK_REPLY:
        return summary
    return gate.request(
        chat_id, action_type=ACTION, impact=ImpactTag.OUTBOUND,
        summary=summary, payload=payload, user_id=user_id,
    )
