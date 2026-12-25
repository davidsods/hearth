"""Run routines the way the scheduler does, with scripted model replies and synthetic mail and calendar (HEA-519)."""

import os
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo


@contextmanager
def use_unattended_read_eval_fixture(metadata, work_dir):
    runs = metadata.get("unattended_runs")
    if not runs:
        yield None
        return

    from nanobot.providers.base import LLMResponse

    from hearth_nb.calendar_read import CalendarEvent, FakeCalendarBackend, set_calendar_backend_for_tests
    from hearth_nb.mail.runtime import FakeMailBackend, MailMessageRow, set_mail_backend_for_tests
    from hearth_nb.scheduled_tasks.runner import run_scheduled_request
    from hearth_nb.scheduled_tasks.store import ScheduledJob
    from hearth_nb.tools.pool import build_hearth_tool_pool

    tz = ZoneInfo("America/New_York")
    drafts, seen = deque(), []

    async def scripted(self, *args, **kwargs):
        seen.append(str(kwargs.get("messages") or args))
        return LLMResponse(content=drafts.popleft(), finish_reason="stop")

    async def replay(settings, gate, chat_id):
        """Each run: ``request``, the model's ``drafts``, phrases it must have ``read``, and the ``reply``."""
        noon = datetime.now(tz).replace(hour=12, minute=0, second=0, microsecond=0)
        for run in runs:
            mail = MailMessageRow("1", "Sam Chen <sam@example.com>", "Juniper workshop", noon.isoformat(), body="Does Friday work?")
            set_mail_backend_for_tests(FakeMailBackend((mail,)))
            set_calendar_backend_for_tests(FakeCalendarBackend([CalendarEvent("Cedar standup", noon, noon + timedelta(minutes=30))]))
            drafts.extend(run["drafts"])
            seen.clear()
            job = ScheduledJob("eval", chat_id, "0 8 * * *", tz.key, "Every day at 8:00 AM", run["request"], 0, None, read_only=True)
            with (
                patch("hearth_nb.app.HearthOllamaProvider.chat", scripted),
                patch("hearth_nb.app.HearthOllamaProvider.chat_stream", scripted),
            ):
                result = await run_scheduled_request(job, settings=settings, tool_pool=build_hearth_tool_pool(settings), approval_gate=gate)
            assert result.reply == run["reply"], result.reply
            assert all(phrase in seen[-1] for phrase in run.get("read", ())), seen[-1][-600:]
            assert not drafts, "Unused model drafts"

    env = {"HEARTH_DATA_DIR": str(work_dir / "nb-unattended-read"), "HEARTH_USER_TIMEZONE": tz.key}
    env |= {f"HEARTH_NB_{name}_ENABLED": "1" for name in ("MAIL_READ", "CALENDAR_READ")}
    try:
        with patch.dict(os.environ, env):
            yield replay
    finally:
        set_mail_backend_for_tests(None)
        set_calendar_backend_for_tests(None)
