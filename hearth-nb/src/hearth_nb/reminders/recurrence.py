"""HEA-433: recurring reminder rules, stored as cron expressions (nanobot CronService runs them)."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_CRON_DOW = {"mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6, "sun": 0}
_DAY_NAMES = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}


def normalize_rule(raw: str, due_local: datetime) -> str | None:
    """``daily`` / ``weekly:mon,wed`` / ``monthly``, or None when the text is not a rule."""
    text = (raw or "").strip().lower().replace("every ", "").strip()
    if text in {"day", "daily", "everyday"}:
        return "daily"
    if text in {"month", "monthly"}:
        return "monthly"
    if text in {"week", "weekly"}:
        return f"weekly:{_DAYS[due_local.weekday()]}"
    if text in {"weekday", "weekdays"}:
        return "weekly:mon,tue,wed,thu,fri"
    text = text.removeprefix("weekly:").removeprefix("weekly ")
    names = [p for p in text.replace(",", " ").replace(" and ", " ").split() if p]
    days = {n[:3] for n in names}
    if names and all(n[:3] in _DAYS for n in names):
        return "weekly:" + ",".join(d for d in _DAYS if d in days)
    return None


def cron_expression(rule: str, due_local: datetime) -> str:
    minute, hour = due_local.minute, due_local.hour
    if rule == "daily":
        return f"{minute} {hour} * * *"
    if rule == "monthly":
        return f"{minute} {hour} {due_local.day} * *"
    days = ",".join(str(_CRON_DOW[d]) for d in rule.removeprefix("weekly:").split(","))
    return f"{minute} {hour} * * {days}"


def describe(rule: str, due_local: datetime) -> str:
    clock = due_local.strftime("%I:%M %p").lstrip("0")
    if rule == "daily":
        return f"every day at {clock}"
    if rule == "monthly":
        return f"every month on day {due_local.day} at {clock}"
    names = [_DAY_NAMES[d] for d in rule.removeprefix("weekly:").split(",")]
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return f"every {joined} at {clock}"


def next_after(cron_expr: str, tz_name: str, after_utc: datetime) -> datetime:
    from croniter import croniter

    base = after_utc.astimezone(ZoneInfo(tz_name))
    return croniter(cron_expr, base).get_next(datetime).astimezone(timezone.utc)
