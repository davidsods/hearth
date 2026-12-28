from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from hearth_nb.calendar_read import CalendarEvent
from hearth_nb.travel_fit import travel_fit

from pathlib import Path

import pytest
import yaml

CASE = Path(__file__).resolve().parents[2] / "evals/features/hea631-travel-fit.yaml"
EXPECTED = yaml.safe_load(CASE.read_text())["cases"][0]["metadata"]["mock_reply"]

ZONE = ZoneInfo("America/Toronto")
END = datetime(2026, 3, 13, 10, tzinfo=ZONE)
FIRST = CalendarEvent("Studio", END.replace(hour=9), END)
SECOND = CalendarEvent("Visit", END.replace(minute=20), END.replace(hour=11))


def report(first=FIRST, second=SECOND, minutes=25, buffer=10, remote=False):
    return travel_fit(first, second, travel_minutes=minutes, buffer_minutes=buffer, remote_destination=remote)


def test_studio_trip():
    assert report() == EXPECTED
    assert "Exact fit" in report(second=replace(SECOND, start_local=END.replace(minute=35)))
    assert "10 min spare" in report(second=replace(SECOND, start_local=END.replace(minute=45)))
    assert "0 min 1 sec short" in report(second=replace(SECOND, start_local=END.replace(minute=34, second=59)))


def test_overnight_and_offsets():
    previous = replace(FIRST, start_local=END.replace(day=12, hour=23))
    other = ZoneInfo("America/Vancouver")
    next_event = replace(SECOND, start_local=SECOND.start_local.astimezone(other),
                         end_local=SECOND.end_local.astimezone(other))
    assert report(previous, next_event) == EXPECTED


def test_spring_transition():
    before = datetime(2026, 3, 8, 1, 55, tzinfo=ZONE)
    after = before.replace(hour=3, minute=10)
    result = report(CalendarEvent("A", before.replace(hour=0), before),
                    CalendarEvent("B", after, after.replace(hour=4)), 15, 0)
    assert "01:55 EST" in result and "Exact fit" in result


@pytest.mark.parametrize("change", [{"busy": False}, {"declined": True}, {"all_day": True}])
def test_skip(change):
    assert "Leave" not in report(first=replace(FIRST, **change))
    assert "Leave" not in report(second=replace(SECOND, **change))


def test_clarifications():
    assert "trip" in report(minutes=None)
    assert "extra" in report(buffer=None)
    assert "whole" in report(minutes=-5)
    assert "zone" in report(second=replace(SECOND, start_local=END.replace(tzinfo=None)))


def test_remote():
    answer = report(minutes=None, remote=True)
    assert "joining in place" in answer and "10 min spare" in answer
    assert "Leave" not in answer
    assert "?" in report(remote=True)


def test_subsecond_shortfall_does_not_round_to_fit():
    start = END.replace(minute=34, second=59, microsecond=999999)
    answer = report(second=replace(SECOND, start_local=start))
    assert "09:59:59.999999" in answer and "0.000001 sec short" in answer
