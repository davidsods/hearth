"""HEA-360: enforce extra trip-planning constraint phrasings (budget of, near downtown, tomorrow, M/D/YY)."""

from datetime import date

import pytest

from hearth_nb import trip_planning
from hearth_nb.trip_planning import TripSelection, _resolve_date, _shortlist, remember_trip

URL = "https://hotel.example/austin"


@pytest.fixture(autouse=True)
def enable_trip(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_TRIP_PLANNING_ENABLED", "1")

    class LocalDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 19)

    monkeypatch.setattr(trip_planning, "date", LocalDate)


def hotel(name, area, start, end, price, offset="-06:00", shown=None, tail=""):
    days = shown or f"{start} 15:00 to {end} 11:00"
    quote = f"{name} {area}, {days}, $" + f"{price} per night." + tail
    return quote, f"{start}T15:00:00{offset}", f"{end}T11:00:00{offset}"


def shortlist(topic, hotels):
    selected = TripSelection.model_validate({"options": [
        {"transport": [], "hotel": {"url": URL, "quote": q, "start": s, "end": e}} for q, s, e in hotels
    ]})
    return _shortlist(topic, selected, {URL: " ".join(q for q, _, _ in hotels)})


def names(options):
    return [o["notes"].split()[0] for o in options]


HOTELS = [
    hotel("Cedar", "Hotel in downtown Austin", "2027-01-07", "2027-01-10", 155),
    hotel("Airport", "Inn in Austin", "2027-01-07", "2027-01-10", 70, tail=" Near the airport."),
    hotel("Oak", "Hotel in downtown Austin", "2026-12-20", "2026-12-22", 90),
    hotel("Elm", "Hotel in downtown Austin", "2027-01-07", "2027-01-09", 70),
    hotel("Lake", "Hotel in downtown Austin", "2027-07-27", "2027-07-29", 70, "-05:00"),
]


@pytest.mark.parametrize("constraint", [
    "with a budget of $" + "100 per night",
    "with a budget of $" + "100/night",
    "budget $" + "100 per night",
    "with a $" + "100 per night budget",
    "with a budget of $" + "100 nightly",
])
def test_budget_of_drops_hotels_over_nightly_budget(constraint):
    opts = shortlist(f"Find a hotel in Austin {constraint}", HOTELS)
    assert names(opts) == ["Airport", "Oak", "Elm"]


def test_budget_of_keeps_hotel_priced_exactly_at_budget():
    opts = shortlist("Find a hotel near downtown Austin with a budget of $" + "90 per night", HOTELS)
    assert names(opts) == ["Oak", "Elm", "Lake"]


def test_budget_of_total_counts_every_night():
    # Cedar: 3 nights x $155; Elm: 2 nights x $70 = $140.
    opts = shortlist("Find a hotel in Austin with a total budget of $" + "150", HOTELS)
    assert "Cedar" not in names(opts) and "Elm" in names(opts)


def test_budget_of_nothing_fits_says_none_fit(tmp_path):
    opts = shortlist("Find a hotel in Austin with a budget of $" + "50 per night", HOTELS)
    assert opts == []
    assert remember_trip(tmp_path, "1", opts) == "I couldn't verify any trip options that meet your constraints."


@pytest.mark.parametrize("topic", [
    "Find a hotel in Austin, near downtown",
    "Find a hotel in Austin near downtown",
    "Find a hotel in Austin, near downtown.",
    "Find a hotel near downtown Austin",
    "Find a hotel in Austin, near the city center",
])
def test_near_downtown_drops_airport_and_non_downtown_hotels(topic):
    plain = hotel("Plain", "Hotel in Austin", "2027-01-07", "2027-01-09", 60)
    opts = shortlist(topic, [*HOTELS, plain])
    assert opts and not {"Airport", "Plain"} & set(names(opts))
    assert set(names(opts)) <= {"Cedar", "Oak", "Elm", "Lake"}


def test_city_without_downtown_still_allows_airport_hotel():
    assert "Airport" in names(shortlist("Find a hotel in Austin", HOTELS))


def test_near_downtown_nothing_fits_returns_empty():
    airport = [HOTELS[1]]
    assert shortlist("Find a hotel in Austin, near downtown", airport) == []


@pytest.mark.parametrize("topic", [
    "Find a hotel in Austin for tomorrow",
    "Find a hotel in Austin tomorrow",
    "Find a hotel tomorrow in Austin",
    "Find a hotel in Austin, tomorrow",
])
def test_tomorrow_drops_stays_on_other_dates(topic):
    assert names(shortlist(topic, HOTELS)) == ["Oak"]


def test_today_drops_stays_on_other_dates():
    assert shortlist("Find a hotel in Austin today", HOTELS) == []


def test_tomorrow_nothing_fits_returns_empty():
    assert shortlist("Find a hotel in Austin for tomorrow", [HOTELS[0], HOTELS[3]]) == []


@pytest.mark.parametrize(("phrase", "expected"), [
    ("1/7/27", date(2027, 1, 7)),
    ("01/07/27", date(2027, 1, 7)),
    ("1/7/2027", date(2027, 1, 7)),
    ("1/7", date(2027, 1, 7)),
    ("7/27", date(2027, 7, 27)),
])
def test_two_digit_slash_year_resolves(phrase, expected):
    assert _resolve_date(phrase, date(2026, 12, 19)) == expected


@pytest.mark.parametrize("topic", ["Find a hotel in Austin on 1/7/27", "Find a hotel in Austin, 1/7/27"])
def test_two_digit_slash_date_is_january_not_july(topic):
    assert names(shortlist(topic, HOTELS)) == ["Cedar", "Airport", "Elm"]


@pytest.mark.parametrize("span", ["1/7/27 to 1/9/27", "1/7/27-1/9/27", "1/7/27 through 1/9/27"])
def test_two_digit_slash_date_range(span):
    assert names(shortlist(f"Find a hotel in Austin {span}", HOTELS)) == ["Elm"]


def test_listing_quote_with_two_digit_slash_year_is_supported():
    elm = hotel("Elm", "Hotel in downtown Austin", "2027-01-07", "2027-01-09", 70, shown="1/7/27 15:00 to 1/9/27 11:00")
    lake = hotel("Lake", "Hotel in downtown Austin", "2027-07-27", "2027-07-29", 70, "-05:00", shown="7/27/27 15:00 to 7/29/27 11:00")
    assert names(shortlist("Find a hotel in Austin 1/7/27 to 1/9/27", [elm, lake])) == ["Elm"]


def test_constraints_stay_behind_trip_planning_flag(monkeypatch):
    monkeypatch.delenv("HEARTH_NB_TRIP_PLANNING_ENABLED")
    assert not trip_planning.trip_research_requested("Find a hotel in Austin, near downtown, with a budget of $" + "100 per night")


def test_listing_naming_downtown_after_city_counts_as_downtown():
    near = hotel("Midtown", "Hotel in Austin near downtown", "2027-01-07", "2027-01-09", 80)
    assert names(shortlist("Find a hotel in Austin, near downtown", [near, HOTELS[1]])) == ["Midtown"]


def test_avoid_downtown_does_not_require_downtown():
    assert "Airport" in names(shortlist("Find a hotel in Austin, avoid downtown", HOTELS))


def test_near_airport_request_keeps_previous_place_handling():
    # A non-downtown landmark stays part of the place, so unrelated hotels are not accepted.
    assert shortlist("Find a hotel in Austin near the airport", HOTELS) == []


def test_tomorrow_range_with_explicit_end_year_uses_today():
    assert names(shortlist("Find a hotel in Austin tomorrow through 12/22/26", HOTELS)) == ["Oak"]


def test_yearless_start_across_new_year_with_two_digit_end_year():
    nye = hotel("NYE", "Hotel in downtown Austin", "2026-12-31", "2027-01-02", 90)
    assert names(shortlist("Find a hotel in Austin 12/31 to 1/2/27", [nye, HOTELS[3]])) == ["NYE"]


def priced(name, area, price_text):
    quote = f"{name} {area}, 2027-01-07 15:00 to 2027-01-10 11:00, {price_text}."
    return quote, "2027-01-07T15:00:00-06:00", "2027-01-10T11:00:00-06:00"


def test_nightly_budget_adds_per_night_fees_and_ignores_totals():
    hotels = [
        priced("Fee", "Hotel in downtown Austin", "$" + "85 per night plus a $" + "20 per night resort fee"),
        priced("Sum", "Hotel in downtown Austin", "$" + "90 per night ($" + "270 total)"),
        priced("Plain", "Hotel in downtown Austin", "$" + "95 per night"),
        priced("Costly", "Hotel in downtown Austin", "$" + "155 per night"),
    ]
    assert names(shortlist("Find a hotel in Austin with a budget of $" + "100 per night", hotels)) == ["Sum", "Plain"]


@pytest.mark.parametrize("tail", [", not near downtown", ", shuttle to downtown", ". 10 minutes by shuttle to downtown"])
def test_downtown_mention_without_proximity_is_not_downtown(tail):
    quote = "Airport Inn in Austin, 2027-01-07 15:00 to 2027-01-10 11:00, $" + "70 per night" + tail + "."
    airport = (quote, "2027-01-07T15:00:00-06:00", "2027-01-10T11:00:00-06:00")
    assert names(shortlist("Find a hotel in Austin, near downtown", [airport, HOTELS[0]])) == ["Cedar"]


@pytest.mark.parametrize("topic", ["Find trains to Downtown Crossing", "Find trains from Boston to Downtown Crossing"])
def test_route_destination_starting_with_downtown_is_kept(topic):
    assert trip_planning._route(topic.split("trains", 1)[1])[1] == "downtown crossing"


@pytest.mark.parametrize("topic", [
    "Find a hotel in Austin tomorrow to 12/19/26",
    "Find a hotel in Austin 2027-01-09 to 1/7/27",
    "Find a hotel in Austin 2/29 to 1/2/28",
])
def test_invalid_ranges_are_not_rolled_into_another_year(topic):
    old = hotel("Old", "Hotel in downtown Austin", "2025-12-20", "2026-12-19", 90)
    assert shortlist(topic, [old, *HOTELS]) == []


def test_relative_range_end_uses_today():
    assert shortlist("Find a hotel in Austin tomorrow through today", HOTELS) == []


@pytest.mark.parametrize(("price_text", "kept"), [
    ("$" + "155 a night, plus a $" + "10 per night resort fee", False),
    ("$" + "85 a night plus a $" + "20 a night resort fee", False),
    ("$" + "80 a night", True),
    ("$" + "95 per night including a $" + "20 per night resort fee", True),
    ("$" + "95 per night incl. $" + "20 resort fee", True),
])
def test_nightly_budget_counts_a_night_rates_and_not_included_fees(price_text, kept):
    opts = shortlist("Find a hotel in Austin with a budget of $" + "100 per night", [priced("Rate", "Hotel in downtown Austin", price_text)])
    assert names(opts) == (["Rate"] if kept else [])


def test_existing_under_nightly_cap_does_not_double_count_included_fee():
    fee = priced("Incl", "Hotel in downtown Austin", "$" + "95 per night including a $" + "20 per night resort fee")
    assert names(shortlist("Find a hotel in Austin under $" + "100/night", [fee])) == ["Incl"]


@pytest.mark.parametrize("tail", [". Free shuttle to downtown Austin", ", shuttle to downtown Austin", ", bus to downtown Austin"])
def test_shuttle_to_downtown_city_is_not_downtown_evidence(tail):
    quote = "Airport Inn in Austin, 2027-01-07 15:00 to 2027-01-10 11:00, $" + "70 per night" + tail + "."
    airport = (quote, "2027-01-07T15:00:00-06:00", "2027-01-10T11:00:00-06:00")
    assert names(shortlist("Find a hotel in Austin, near downtown", [airport, HOTELS[0]])) == ["Cedar"]


def test_downtown_city_phrase_still_counts_as_downtown():
    quote = "Midtown Hotel in Austin, downtown Austin location, 2027-01-07 15:00 to 2027-01-10 11:00, $" + "80 per night."
    mid = (quote, "2027-01-07T15:00:00-06:00", "2027-01-10T11:00:00-06:00")
    assert names(shortlist("Find a hotel in Austin, near downtown", [mid])) == ["Midtown"]
