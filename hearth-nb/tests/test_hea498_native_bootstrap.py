"""First-connection memory through the native action handler."""

import asyncio
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from hearth_nb import calendar_read, mac_checks
from hearth_nb.app import load_settings
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.notebook.store import list_active_notes
from hearth_nb.settings import reload_settings

PRIVATE_TITLES = ("Recovery code is river", "Chemotherapy appointment", "Payment details for rent")
TITLES = ("Weekly pottery practice", "Orchard team planning")
START = {"action": "review_first_calendar", "chat": "setup-chat"}


def test_hea678_reviews_calendar_once_and_saves_only_confirmed_items(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", "")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.setenv("HEARTH_NB_MEMORY_BOOTSTRAP_ENABLED", "0")
    settings = load_settings()
    reload_settings()
    config = tmp_path / "connection-scopes.json"

    def connect(identifier):
        config.write_text(json.dumps({"calendar": {"id": identifier} if identifier else None}))

    reads = []
    begins = datetime.now(timezone.utc) - timedelta(days=1)

    class Calendar(calendar_read.FakeCalendarBackend):
        def list_events(self, **kwargs):
            reads.append(self.permission)
            return super().list_events(**kwargs)

    backend = Calendar([
        calendar_read.CalendarEvent(title, begins, begins + timedelta(minutes=30), notes="Private note sentinel")
        for title in (*TITLES, *PRIVATE_TITLES)
    ], permission="denied")
    requests = []

    async def model(_, request):
        body = json.loads(request.content)
        records = json.loads(body["messages"][-1]["content"])
        requests.append(records)
        assert body["model"] == "qwen4:35b-a3b"
        assert {tuple(record) for record in records.values()} == {("Calendar", title) for title in TITLES}
        facts = [dict(record=int(index), quote=title, text=title, category="Commitments")
                 for index, (_, title) in records.items()]
        return httpx.Response(200, json={"message": {"content": json.dumps({"facts": facts})}})

    def send(payload):
        return asyncio.run(mac_checks.handle(settings, payload))

    def saved():
        return [note.body for note in list_active_notes(hearth_db_store(tmp_path))]

    def after_restart(payload):
        script = """
import asyncio
import json
import sys
from hearth_nb import calendar_read, mac_checks
from hearth_nb.app import load_settings
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.notebook.store import list_active_notes

class NoRead:
    def list_events(self, **kwargs):
        raise AssertionError("Read after restart")

calendar_read.set_calendar_backend_for_tests(NoRead())
settings = load_settings()
result = asyncio.run(mac_checks.handle(settings, json.loads(sys.argv[1])))
print(json.dumps([result["reply"], [note.body for note in list_active_notes(hearth_db_store(settings.data_dir))]]))
"""
        # The fresh interpreter does not inherit pytest's source import path.
        env = {
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "HEARTH_DATA_DIR": str(tmp_path),
            "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
            "HEARTH_NB_CONNECTION_SCOPES": "1",
            "HEARTH_NB_MEMORY_BOOTSTRAP_ENABLED": "1",
        }
        reloaded = subprocess.run(
            [sys.executable, "-c", script, json.dumps(payload)], env=env,
            capture_output=True, text=True, timeout=30,
        )
        assert reloaded.returncode == 0, reloaded.stderr
        return json.loads(reloaded.stdout)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", model)
    calendar_read.set_calendar_backend_for_tests(backend)
    try:
        connect("work")
        assert send(START)["reply"] == ""
        monkeypatch.setenv("HEARTH_NB_MEMORY_BOOTSTRAP_ENABLED", "1")
        connect(None)
        assert send(START)["reply"] == ""
        assert not reads and not requests and not saved()
        connect("work")
        assert send(START)["reply"] == ""
        assert reads == ["denied"] and not requests and not saved()

        backend.permission = "granted"
        proposal = send(START)
        assert all(title in proposal["reply"] for title in TITLES)
        assert all(title not in proposal["reply"] for title in PRIVATE_TITLES)
        assert not saved()

        confirm = {"action": "confirm_calendar_memory", "chat": START["chat"],
                   "proposal_id": proposal["proposal_id"], "selected": [1]}
        refusal, reloaded_notes = after_restart(confirm)
        assert "no current memory summary" in refusal and not reloaded_notes
        for overrides in ({"chat": "different-chat"}, {"proposal_id": "old"}):
            assert "no current memory summary" in send(confirm | overrides)["reply"]
            assert not saved()
        assert "Choose item numbers" in send(confirm | {"selected": [3]})["reply"]
        assert not saved()
        assert "Saved 1 memory item" in send(confirm)["reply"]
        assert saved() == [TITLES[0]]
        assert "no current memory summary" in send(confirm)["reply"]

        connect("another-calendar")
        assert send(START)["reply"] == ""
        assert reads == ["denied", "granted"] and len(requests) == 1
        assert after_restart(START) == ["", [TITLES[0]]]
    finally:
        calendar_read.reset_calendar_backend_for_tests()
        monkeypatch.undo()
        reload_settings()
