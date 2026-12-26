"""One step of the real early-meeting service for the Mac end-to-end check (HEA-505).

The Swift check starts this the way the app starts ``mac-check``: JSON on stdin, one JSON line back. The local
model's reading, the calendar and the clock are synthetic. ``at`` sets the time, and ``tick`` is the background service.
"""

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/New_York")


def main() -> None:
    from hearth_nb import calendar_read, mac_checks

    step = json.loads(sys.stdin.read())
    settings = SimpleNamespace(data_dir=Path(os.environ["HEARTH_DATA_DIR"]))
    begins = datetime.fromisoformat(step.get("meeting", "2030-01-08T08:30")).replace(tzinfo=ZONE)
    event = calendar_read.CalendarEvent("Synthetic standup", begins, begins + timedelta(minutes=30))
    calendar_read.set_calendar_backend_for_tests(calendar_read.FakeCalendarBackend([event], permission="granted"))

    async def read(settings, *, model_cls, user, **kwargs):
        create = "first meeting" in user.split("Message: ", 1)[1]
        return model_cls(operation="create" if create else "none", check_time="", meeting_before="09:00" if create else "")

    now = datetime.fromisoformat(step["at"]).replace(tzinfo=ZONE).timestamp()
    with (
        patch.object(mac_checks, "clock", lambda: now),
        patch.object(mac_checks, "local_zone", lambda: ZONE),
        patch("hearth_nb.research_ollama.ollama_json_chat", read),
    ):
        if step["action"] == "tick":
            mac_checks.tick(settings)
            reply = ""
        else:
            reply = asyncio.run(mac_checks.handle(settings, step))["reply"]
    print(json.dumps({"reply": reply}))


if __name__ == "__main__":
    main()
