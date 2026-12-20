"""Explicit checkout constraints use both requested dates, not just check-in."""

import pytest

from test_hea360_trip_constraints import HOTELS, enable_trip, hotel, names, shortlist

EXTRA = hotel("WrongCheckout", "Hotel in downtown Austin", "2026-12-20", "2026-12-23", 80)


@pytest.mark.parametrize("dates", [
    "for tomorrow, checking out 12/22/26",
    "for tomorrow and checking out on 12/22/2026",
    "for Sunday; check-out on 2026-12-22",
    "for 12/20/26, checkout 12/22/26",
])
def test_explicit_checkout_removes_wrong_length_stays(dates):
    assert names(shortlist(f"Find a hotel in Austin {dates}.", [*HOTELS, EXTRA])) == ["Oak"]


@pytest.mark.parametrize("checkout", ["12/19/26", "12/32/26", "2026-12-20"])
def test_explicit_checkout_rejects_invalid_or_nonpositive_stays(checkout):
    assert shortlist(f"Find a hotel in Austin for tomorrow, checking out {checkout}.", [*HOTELS, EXTRA]) == []


def test_other_date_mentions_do_not_supply_checkout():
    topic = "Find a hotel in Austin for tomorrow, meals on 12/22/26."
    assert names(shortlist(topic, [*HOTELS, EXTRA])) == ["Oak", "WrongCheckout"]
