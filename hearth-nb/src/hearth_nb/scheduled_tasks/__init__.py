"""HEA-336: scheduled tasks (slice 1: job store, schedule parser, catch-up)."""

from hearth_nb.scheduled_tasks.schedule import (
    ParsedJob,
    ScheduleClarify,
    due_slot_ms,
    parse_scheduled_request,
)
from hearth_nb.scheduled_tasks.store import ScheduledJob, SQLiteScheduledJobStore


def scheduled_tasks_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value("HEARTH_NB_SCHEDULED_TASKS_ENABLED")


def runner_ready() -> bool:
    """True only while the tick service is running, so a job is never promised without a clock."""
    from hearth_nb.scheduled_tasks.service import service_running

    return service_running()


__all__ = [
    "ParsedJob",
    "ScheduleClarify",
    "ScheduledJob",
    "SQLiteScheduledJobStore",
    "due_slot_ms",
    "parse_scheduled_request",
    "runner_ready",
    "scheduled_tasks_enabled",
]
