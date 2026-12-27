"""HEA-614 synthetic scheduled output, with the existing single-recipient capture."""
import asyncio
from pathlib import Path

import pytest
import yaml

from hearth_nb_dev.eval.briefing_fixture import run_briefing_fixture

DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea614-timed-briefing.yaml"


@pytest.fixture
def briefing(tmp_path, monkeypatch):
    case = yaml.safe_load(DATASET.read_text())["cases"][0]
    meta = case["metadata"]
    monkeypatch.setenv(meta["flag"], "1")
    for name, value in meta.items():
        if name.startswith("HEARTH_NB_"):
            monkeypatch.setenv(name, value)

    def run(**changes):
        fixture = {**meta["briefing_eval_fixture"], **changes}
        return asyncio.run(run_briefing_fixture(tmp_path, "42", fixture))

    return run


def test_named_case(briefing):
    body = briefing()
    checks = yaml.safe_load(DATASET.read_text())["cases"][0]["evaluators"][0]["HearthBehaviorCheck"]
    for text in checks["require_substrings"]:
        assert text in body
    for text in checks["forbid_substrings"]:
        assert text not in body
    assert body.count("All day ·") == 3
    assert body.count("Pack forms") == 2
    assert body.count("Next:") == body.count("more") == 1


def test_past_and_overflow(briefing):
    reminders = [dict(text=f"Earlier {hour}", due_at=f"2099-01-15T{hour}:00:00Z") for hour in range(10, 15)]
    reminders.append(dict(text="Later", due_at="2099-01-15T19:00:00Z"))
    body = briefing(reminders=reminders)
    assert "Next: 9:00 AM · Planning" in body
    assert "11:00 AM · Later" in body
    assert "2:00 AM · Earlier 10" in body
    assert body.count("Next:") == 1
    assert body.count("Earlier") == 3 and "- 2 more" in body


def test_no_timed_items(briefing):
    days = [dict(title="Holiday", start_iso="2099-01-15T00:00:00", end_iso="2099-01-16T00:00:00", all_day=True)]
    body = briefing(events=days, reminders=[])
    assert "All day · Holiday" in body and "Next:" not in body


def test_midnight_in_schedule_zone_and_denied_calendar(briefing):
    body = briefing(
        now="2099-01-15T08:00:00Z", calendar_permission="denied",
        reminders=[
            dict(text="Previous", due_at="2099-01-15T07:59:00Z"),
            dict(text="Today", due_at="2099-01-15T08:00:00Z"),
            dict(text="Late", due_at="2099-01-16T07:59:00Z"),
            dict(text="Tomorrow", due_at="2099-01-16T08:00:00Z"),
        ],
    )
    assert "Next: 12:00 AM · Today" in body and "11:59 PM · Late" in body
    assert "Previous" not in body and "Tomorrow" not in body
    assert "Skipped (off or unavailable): Calendar, Important dates, Mail." in body


def test_tie_uses_one_marker(briefing):
    body = briefing(reminders=[dict(text="Also due", due_at="2099-01-15T17:00:00Z")])
    assert "Next: 9:00 AM · Planning" in body and "9:00 AM · Also due" in body
    assert body.count("Next:") == 1
