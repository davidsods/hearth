"""Replay one Mac chat's early-meeting check: synthetic calendar, scripted model reads, fake clock (HEA-509)."""

import json
import os
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/New_York")
CHAT = "synthetic-chat"


@contextmanager
def use_mac_checks_eval_fixture(metadata, work_dir):
    script = metadata.get("mac_checks")
    if not script:
        yield None
        return

    from hearth_nb import calendar_read, mac_checks

    data_dir = work_dir / "nb-mac-checks"
    data_dir.mkdir(parents=True, exist_ok=True)
    now, responses = [0.0], deque(script.get("structured", ()))

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate(responses.popleft())

    def calendar(step):
        events = []
        for title, start in step.get("meetings", {}).items():
            begins = datetime.fromisoformat(start).replace(tzinfo=ZONE)
            events.append(calendar_read.CalendarEvent(title, begins, begins + timedelta(minutes=30)))
        return calendar_read.FakeCalendarBackend(events, permission=step.get("permission", "granted"))

    async def replay(settings):
        """Steps set the clock ``at``, then run one app ``action`` or the background service, then compare what the app shows."""
        with mac_checks.CheckStore(settings.data_dir)._db.conn as conn:  # repeats share one data folder
            conn.execute("DELETE FROM mac_checks")
            conn.execute("DELETE FROM mac_check_updates")
        for step in script["steps"]:
            now[0] = datetime.fromisoformat(step["at"]).replace(tzinfo=ZONE).timestamp()
            calendar_read.set_calendar_backend_for_tests(calendar(step))
            reply = ""
            if "action" in step:
                reply = (await mac_checks.handle(settings, {"chat": CHAT, **step["action"]}))["reply"]
            else:
                mac_checks.tick(settings)
                mac_checks.tick(settings)
            assert all(phrase in reply for phrase in step.get("reply", ())), reply
            shown = json.loads((settings.data_dir / mac_checks.SNAPSHOT).read_text())
            assert [c["state"] for c in shown["checks"]] == step["state"], shown
            assert [u["text"] for u in shown["updates"]] == step.get("updates", []), shown
            note = "".join(c["note"] for c in shown["checks"])
            assert (step["note"] in note) if step.get("note") else not note, note
        assert not responses, "Unused structured responses"

    env = {"HEARTH_DATA_DIR": str(data_dir), "HEARTH_NB_MAC_CHECKS_ENABLED": "1", "HEARTH_NB_CONNECTION_SCOPES": "1"}
    (data_dir / "connection-scopes.json").write_text(json.dumps({"calendar": {"id": "synthetic", "label": "Work · Test"}}))
    try:
        with (
            patch.dict(os.environ, env),
            patch.object(mac_checks, "clock", lambda: now[0]),
            patch.object(mac_checks, "local_zone", lambda: ZONE),
            patch("hearth_nb.research_ollama.ollama_json_chat", respond),
        ):
            yield replay
    finally:
        calendar_read.set_calendar_backend_for_tests(None)
