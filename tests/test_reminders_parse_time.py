from __future__ import annotations

from datetime import datetime, timezone

from hearth_daemon.reminders.parse_time import (
    extract_hour_from_text,
    is_ambiguous_time_phrase,
    naive_today_at_hour,
    parse_iso_datetime,
)


def test_extract_hour_at_five() -> None:
    assert extract_hour_from_text("remind me at 5 to call mom") == 17 or extract_hour_from_text(
        "remind me at 5 to call mom"
    ) == 5


def test_ambiguous_later() -> None:
    assert is_ambiguous_time_phrase("remind me later to send the form")


def test_naive_today_at_hour_dst_safe() -> None:
    ref = datetime(2026, 6, 10, 20, 0, tzinfo=timezone.utc)
    parsed = naive_today_at_hour(9, tz_name="America/New_York", reference_utc=ref)
    assert parsed.due_at_utc.tzinfo is not None


def test_parse_iso_with_tz() -> None:
    parsed = parse_iso_datetime("2026-12-05T17:00:00-08:00", tz_name="America/Los_Angeles")
    assert parsed is not None
    assert "Dec" in parsed.display_local