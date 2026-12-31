"""The Mac helper returns scoped composer ideas without creating a check."""

import json
from datetime import UTC, datetime, timedelta

from hearth_nb import calendar_read, mac_checks
from hearth_nb.mail import runtime as mail
from hearth_nb.settings import get_settings


def test_mac_ideas_are_scoped_read_only_and_survive_a_source_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.delenv("HEARTH_NB_DAY_ONE_IDEAS_ENABLED", raising=False)
    get_settings.cache_clear()
    now = datetime.now(UTC)
    start = now + timedelta(days=2)
    events = [calendar_read.CalendarEvent("Design review", start, start + timedelta(hours=1))]
    reads = []

    class Calendar(calendar_read.FakeCalendarBackend):
        def list_events(self, **window):
            reads.append("calendar")
            if self.permission == "unavailable":
                raise OSError("private Calendar error")
            return super().list_events(**window)

    class Mail(mail.FakeMailBackend):
        def list_recent(self, **query):
            reads.append("mail")
            return super().list_recent(**query)

    calendar = Calendar(events)
    inbox = Mail((
        mail.MailMessageRow("1", "Taylor", "Venue options", now.isoformat(), mailbox="Projects"),
        mail.MailMessageRow("2", "Alex", "Outside the selection", now.isoformat(), mailbox="INBOX"),
    ))
    scopes = tmp_path / "connection-scopes.json"
    scopes.write_text(json.dumps({
        "calendar": {"id": "work"},
        "email": {"account": "test-account", "path": ["Projects"]},
    }))
    calendar_read.set_calendar_backend_for_tests(calendar)
    mail.set_mail_backend_for_tests(inbox)

    def request():
        before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
        response = json.loads(mac_checks.run_cli('{"action":"day_one_ideas"}'))
        assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
        assert not inbox.drafts
        return response["ideas"]

    try:
        assert request() == []
        assert reads == []
        monkeypatch.setenv("HEARTH_NB_DAY_ONE_IDEAS_ENABLED", "1")
        ideas = request()
        assert 3 <= len(ideas) <= 5
        assert all(idea["text"] and idea["draft"] for idea in ideas)
        assert any("Design review" in idea["text"] and "calendar" in idea["draft"] for idea in ideas)
        assert {
            "text": "Review the email “Venue options”",
            "draft": "Summarize the email with subject “Venue options”.",
        } in ideas
        assert "Outside the selection" not in json.dumps(ideas)

        calendar.permission = "unavailable"
        ideas = request()
        assert 3 <= len(ideas) <= 5
        assert any("Venue options" in idea["text"] for idea in ideas)
        assert all("calendar" not in idea["draft"].casefold() for idea in ideas)
        assert "private Calendar error" not in json.dumps(ideas)

        scopes.write_text("{}")
        reads.clear()
        assert request() == []
        assert reads == []
    finally:
        calendar_read.set_calendar_backend_for_tests(None)
        mail.reset_mail_backend_for_tests()
        get_settings.cache_clear()
