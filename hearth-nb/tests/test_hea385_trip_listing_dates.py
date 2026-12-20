"""Relative words in listings are not proof of a calendar date."""

import pytest

from test_hea360_trip_constraints import enable_trip, hotel, names, shortlist


@pytest.mark.parametrize("prefix", ["Today through tomorrow offer: ", "Monday to Tuesday promo: "])
def test_quoted_relative_promotions_do_not_override_explicit_stay(prefix):
    listing = hotel(prefix + "Oak", "Hotel in downtown Austin", "2026-12-20", "2026-12-22", 90)

    opts = shortlist("Find a hotel in Austin tomorrow through 12/22/26", [listing])

    assert len(opts) == 1 and "Oak Hotel" in opts[0]["notes"]
    assert opts[0]["start"].startswith("2026-12-20")
    assert opts[0]["end"].startswith("2026-12-22")


def test_only_relative_source_dates_cannot_verify_model_supplied_dates():
    listing = hotel(
        "Oak", "Hotel in Austin", "2026-12-20", "2026-12-21", 90, shown="today through tomorrow"
    )

    assert shortlist("Find a hotel in Austin tomorrow", [listing]) == []


def test_conflicting_explicit_dates_still_reject_listing():
    listing = hotel(
        "Oak", "Hotel in Austin", "2026-12-20", "2026-12-22", 90,
        shown="today through tomorrow offer; 2026-12-20 15:00 to 2026-12-23 11:00",
    )

    assert names(shortlist("Find a hotel in Austin tomorrow", [listing])) == []
