from datetime import date, datetime
from zoneinfo import ZoneInfo

from hearth_nb.obligation_review import Alert, ListDeadline, review_obligations

from pathlib import Path

import pytest
import yaml

CASE = Path(__file__).resolve().parents[2] / "evals/features/hea630-obligation-review.yaml"
EXPECTED = yaml.safe_load(CASE.read_text())["cases"][0]["metadata"]["mock_reply"]

NOW = datetime(2026, 3, 13, 12, tzinfo=ZoneInfo("America/Toronto"))
FRIDAY = NOW.date()
WED = date(2026, 3, 11)
FOUR = NOW.replace(hour=16)
ITEM = ListDeadline("a", 1, "Studio", "Send quote", WED)
REMINDER = Alert("a", "call", "Call Jo", FOUR, "pending")


def test_friday_review():
    items = [ITEM, ListDeadline("a", 2, "Work", "Checked", date(2026, 3, 12), True),
             ListDeadline("a", 3, "Home", "Buy paint", FRIDAY),
             ListDeadline("b", 1, "Private", "Secret", WED)]
    alerts = [Alert("a", "wed", "Send quote", NOW.replace(day=11), "fired", 1),
              Alert("a", "thu", "Checked", FOUR, "pending", 2),
              Alert("b", "call", "Private", FOUR, "pending"), REMINDER, REMINDER]
    assert review_obligations("a", NOW, items, alerts, since=date(2026, 3, 9)) == EXPECTED


def test_stable_links_only():
    other = ListDeadline("a", 2, "Home", "Send quote", WED)
    alerts = [Alert("a", "1", "Send quote", FOUR, "pending", 1),
              Alert("a", "2", "Send quote", FOUR, "pending")]
    result = review_obligations("a", NOW, [ITEM, ITEM, other], alerts)
    assert result.count("Send quote") == 3
    assert "(Studio)" in result and "(Home)" in result and "(reminder)" in result


@pytest.mark.parametrize("status", ["fired", "completed", "canceled"])
def test_inactive(status):
    assert "Private" not in review_obligations("a", NOW, [], [Alert("a", "id", "Private", FOUR, status)])


def test_coverage():
    partial = review_obligations("a", NOW, [ITEM], None)
    assert "Send quote" in partial and "reminders unavailable" in partial
    linked = Alert("a", "id", "Unknown", FOUR, "pending", 1)
    result = review_obligations("a", NOW, None, [linked, REMINDER])
    assert "lists unavailable" in result and "unverified" in result and "Call Jo" in result
    assert "Unknown" not in result
    assert "supplied rows" in review_obligations("a", NOW, [], [])
    assert review_obligations("a", NOW, None, None).count("unavailable") == 2


def test_local_dates_and_window():
    west = NOW.astimezone(ZoneInfo("America/Vancouver"))
    items = [ITEM, ListDeadline("a", 3, "Home", "Friday", FRIDAY),
             ListDeadline("a", 4, "Home", "Tomorrow", date(2026, 3, 14))]
    result = review_obligations("a", west, items, [REMINDER], since=FRIDAY)
    assert "2026-03-13 · Friday" in result and "13:00 PDT" in result
    assert "Overdue" not in result and "Tomorrow" not in result


def test_dst_fold_and_invalid_input():
    first = datetime(2026, 11, 1, 1, 45, tzinfo=NOW.tzinfo)
    second = first.replace(minute=15, fold=1)
    assert "Overdue" in review_obligations("a", second, [], [Alert("a", "x", "Earlier", first, "pending")])
    with pytest.raises(ValueError):
        review_obligations("", NOW, [], [])
    with pytest.raises(ValueError):
        review_obligations("a", NOW.replace(tzinfo=None), [], [])
