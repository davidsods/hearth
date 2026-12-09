"""Minimal runtime smoke tests (HEA-93)."""

import pytest

from hearth_nb.directions.runtime import parse_travel_time_request


def test_parse_travel_time_request_drive_to_sfo() -> None:
    parsed = parse_travel_time_request("how long to drive to SFO right now?")
    assert parsed is not None
    assert "sfo" in parsed[0].lower()
