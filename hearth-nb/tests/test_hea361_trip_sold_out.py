"""HEA-361: reject listings whose quote is followed by a labeled or worded unavailable status."""

import pytest

from hearth_nb.trip_planning import TripSelection, _shortlist

URL = "https://hotel.example/austin"
CEDAR = "Cedar Hotel in downtown Austin, 2027-01-07 15:00 to 2027-01-10 11:00, $90 per night."
ELM = "Elm Hotel in downtown Austin, 2027-01-07 15:00 to 2027-01-10 11:00, $95 per night."


@pytest.fixture(autouse=True)
def enable_trip(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_TRIP_PLANNING_ENABLED", "1")


def shortlist(page, quotes=(CEDAR,)):
    selected = TripSelection.model_validate({"options": [{"transport": [], "hotel": {
        "url": URL, "quote": q, "start": "2027-01-07T15:00:00-06:00", "end": "2027-01-10T11:00:00-06:00",
    }} for q in quotes]})
    return _shortlist("Find a hotel near downtown Austin 2027-01-07 to 2027-01-10", selected, {URL: page})


@pytest.mark.parametrize("status", [
    " (SOLD OUT)",
    " — unavailable",
    " Availability: sold out",
    " Status: unavailable",
    " Availability - Sold Out",
    " [Status: booked out]",
    " Booking status: fully booked",
    " is sold out",
    " currently unavailable",
    " Booked out",
    " No rooms available",
    " No seats left",
    " No availability",
    " Waitlisted",
    " (Availability: sold out)",
    " Availability: (sold out)",
    " Availability: not available",
    " Status: no longer available",
    " is not currently available",
    " Fully booked",
    " Availability: no rooms are available.",
    " Rooms are sold out.",
    " | Availability: sold out.",
    " Fully booked for Jan 8-9.",
    " Sold out — call for waitlist.",
    " Room status: unavailable.",
    " Rooms sold out.",
    " Seats are sold out.",
])
def test_quote_followed_by_unavailable_status_is_rejected(status):
    assert shortlist(CEDAR + status) == []
    assert shortlist(f"{CEDAR}{status} {ELM}", (CEDAR, ELM)) == shortlist(ELM, (ELM,))


@pytest.mark.parametrize("status", [
    "",
    " Available",
    " Availability: available",
    " Status: available",
    " Rooms available",
    " not sold out",
    " Not unavailable",
    " Availability: not sold out",
    " is not sold out",
    " Waitlist available? No, rooms available.",
    " No availability restrictions.",
])
def test_available_or_negated_status_keeps_listing(status):
    assert len(shortlist(CEDAR + status)) == 1


@pytest.mark.parametrize("later", [
    f" {ELM} Availability: sold out",
    f" {ELM} (SOLD OUT)",
    " See sold out dates below.",
    " Other hotels nearby are fully booked.",
])
def test_later_listing_sold_out_does_not_reject_earlier_listing(later):
    opts = shortlist(CEDAR + later)
    assert len(opts) == 1 and opts[0]["notes"].startswith(CEDAR)


def test_only_the_sold_out_listing_is_dropped_when_it_is_second():
    opts = shortlist(f"{CEDAR} {ELM} Status: unavailable", (CEDAR, ELM))
    assert len(opts) == 1 and opts[0]["notes"].startswith(CEDAR)


def test_change_is_inert_when_trip_planning_flag_off(monkeypatch):
    from hearth_nb import research_turn

    monkeypatch.delenv("HEARTH_NB_TRIP_PLANNING_ENABLED")
    assert not research_turn.user_message_requests_research_turn("Find a hotel near downtown Austin")



QUOTE_WITH_STATUS = [
    (" Availability: sold out.", 0),
    (" Status: unavailable", 0),
    (" not sold out.", 1),
    (" Availability: not sold out.", 1),
    (" Availability: not currently sold out.", 1),
    (" is not yet unavailable.", 1),
    (" Room status: unavailable.", 0),
]


@pytest.mark.parametrize(("suffix", "expected"), QUOTE_WITH_STATUS)
def test_status_copied_inside_selected_quote(suffix, expected):
    quote = CEDAR + suffix
    assert len(shortlist(f"{quote} {ELM}", (quote,))) == expected


# Review regressions: these sold-out listings must stay rejected (origin/main rejected the bare forms).
@pytest.mark.parametrize("status", [
    " Sold out — Call to join the waitlist ($20 deposit).",
    " Sold out dates: 2027-01-07 to 2027-01-10",
])
def test_regression_sold_out_with_dash_or_dates_label_still_rejected(status):
    assert shortlist(CEDAR + status) == []


def test_regression_negated_status_inside_quote_keeps_listing():
    quote = CEDAR + " Availability: not currently sold out."
    assert len(shortlist(f"{quote} {ELM}", (quote,))) == 1


def test_regression_no_availability_restrictions_keeps_listing():
    assert len(shortlist(CEDAR + " No availability restrictions.")) == 1


def test_regression_room_status_and_rooms_sold_out_rejected():
    for status in (" Room status: unavailable.", " Rooms sold out."):
        assert shortlist(CEDAR + status) == []
