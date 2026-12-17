"""Hermetic routing and ranking regressions for HEA-229."""

import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb import research_turn, trip_planning
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.intent_router import TurnIntent, resolve_turn_route
from hearth_nb.trip_planning import TripSelection, _shortlist, trip_option_number
from hearth_nb.turn.handlers.research import ResearchHandler
from hearth_nb.web_search_runtime import HttpsFetchResult


@pytest.fixture(autouse=True)
def enable_trip(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_TRIP_PLANNING_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_RESEARCH_ENABLED", "1")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")


@pytest.mark.parametrize(("text", "intent"), [
    ("Find my hotel confirmation in my inbox", TurnIntent.MAIL_READ),
    ("Research my hotel confirmation in my inbox", TurnIntent.MAIL_READ),
    ("Find my train tickets in my local files", TurnIntent.FILE_LOCAL),
])
def test_private_trip_lookup_never_reaches_web(monkeypatch, tmp_path, text, intent):
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    web_calls = Mock()
    for name in ("_search_step", "_fetch_step", "_plan_sub_questions"):
        monkeypatch.setattr(research_turn, name, web_calls)
    settings = SimpleNamespace(data_dir=tmp_path, intent_router_mode="ollama")
    route = asyncio.run(resolve_turn_route(text, settings))
    assert route.turn_intent == intent
    assert route.tool_profile == "no_web"
    ctx = SimpleNamespace(user_text=text, settings=settings, turn_route=route, chat_id="1",
                          source_message_id="1", tracing_hook=Mock())
    handler = ResearchHandler()
    assert not handler.match(ctx)
    assert asyncio.run(handler.handle(ctx)) is None
    assert not asyncio.run(research_turn.run_research_turn(text, settings=settings)).ok
    web_calls.assert_not_called()


@pytest.mark.parametrize("text", [
    "Research flights in the attached PDF",
    "Find my flight itinerary in Downloads",
    "Look up the itinerary I saved",
])
def test_trip_text_with_private_sources_stays_local(monkeypatch, tmp_path, text):
    monkeypatch.delenv("HEARTH_NB_TRIP_PLANNING_ENABLED")
    search = AsyncMock()
    monkeypatch.setattr(research_turn, "_search_step", search)
    settings = SimpleNamespace(data_dir=tmp_path, intent_router_mode="ollama")
    assert asyncio.run(resolve_turn_route(text, settings)).tool_profile in {"none", "no_web"}
    assert not ResearchHandler().match(SimpleNamespace(user_text=text))
    assert not asyncio.run(research_turn.run_research_turn(text, settings=settings)).ok
    search.assert_not_awaited()


@pytest.mark.parametrize("text", [
    "Find the flights in my booking confirmation",
    "Research the hotel in my reservation",
    "Find my confirmation for the train",
])
def test_private_booking_confirmation_never_reaches_web(monkeypatch, tmp_path, text):
    search = AsyncMock()
    monkeypatch.setattr(research_turn, "_search_step", search)
    settings = SimpleNamespace(data_dir=tmp_path, intent_router_mode="deterministic")
    assert trip_planning.private_trip_lookup(text)
    assert not research_turn.user_message_requests_research_turn(text)
    assert asyncio.run(resolve_turn_route(text, settings)).tool_profile in {"none", "no_web"}
    assert not ResearchHandler().match(SimpleNamespace(user_text=text))
    assert not asyncio.run(research_turn.run_research_turn(text, settings=settings)).ok
    search.assert_not_awaited()


@pytest.mark.parametrize("field", ["doc_view", "file_context"])
@pytest.mark.parametrize("text", [
    "Research what flights in this are refundable",
    "Research what hotels in this are cheapest",
])
def test_attached_document_travel_questions_skip_web_research(monkeypatch, tmp_path, field, text):
    search = AsyncMock()
    monkeypatch.setattr(research_turn, "_search_step", search)
    handler = ResearchHandler()
    assert handler.match(SimpleNamespace(user_text=text))
    assert not handler.match(SimpleNamespace(user_text=text, **{field: "private PDF context"}))
    search.assert_not_awaited()


@pytest.mark.parametrize("field", ["doc_view", "file_context"])
def test_trip_handler_skips_attached_document_turns(field):
    text = "Find flights from Boston to Austin"
    handler = ResearchHandler()
    assert handler.match(SimpleNamespace(user_text=text))
    assert not handler.match(SimpleNamespace(user_text=text, **{field: "private PDF context"}))


@pytest.mark.parametrize("text", ["Could you put option 2 on my calendar?", "Can you add option 2 to my calendar?"])
def test_polite_calendar_handoff(text):
    assert trip_option_number(text) == 2


@pytest.mark.parametrize(("constraint", "expected"), [
    ("1/14/2027-1/17/2027", 3),
    ("1/14-1/17", 3),
    ("01/14 to 1/17/2027", 3),
    ("1/15-1/17", 0),
    ("under $100/night", 1),
    ("below $285 total", 0),
    ("total max $285", 1),
    ("max $95", 1),
    ("just one", 1),
    ("only one", 1),
    ("top 2", 2),
    ("best 2", 2),
])
def test_hotel_shortlist_enforces_constraints(monkeypatch, constraint, expected):
    class LocalDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 17)

    monkeypatch.setattr(trip_planning, "date", LocalDate)
    url = "https://hotel.example/austin"
    quotes = [f"{name} Hotel in downtown Austin, 1/14 15:00 to 1/17 11:00, ${price} per night."
              for name, price in [("Cedar", 100), ("Oak", 95), ("Pine", 130)]]
    selected = TripSelection.model_validate({"options": [{"transport": [], "hotel": {
        "url": url, "quote": quote, "start": "2027-01-14T15:00:00-06:00", "end": "2027-01-17T11:00:00-06:00",
    }} for quote in quotes]})
    opts = _shortlist(f"Find a hotel near downtown Austin {constraint}", selected, {url: " ".join(quotes)})
    assert len(opts) == expected
    if "night" in constraint or "max" in constraint:
        assert opts[0]["notes"].startswith(quotes[1])


@pytest.mark.parametrize(("suffix", "expected"), [("", 1), (" (SOLD OUT)", 0), (" — unavailable", 0)])
def test_flight_origin_red_eye_and_availability(suffix, expected):
    url = "https://air.example/austin"
    listings = [
        ("Flight BOS to AUS 1/14/2027 09:00 to 12:30 $100.", "09:00:00-05:00", "12:30:00-06:00", suffix),
        ("Flight BOS to AUS 1/14/2027 04:30 to 08:30 $90.", "04:30:00-05:00", "08:30:00-06:00", ""),
        ("Flight SFO to AUS 1/14/2027 09:00 to 14:30 $80.", "09:00:00-08:00", "14:30:00-06:00", ""),
    ]
    selected = TripSelection.model_validate({"options": [{"transport": [{
        "url": url, "quote": quote, "start": f"2027-01-14T{start}", "end": f"2027-01-14T{end}",
    }]} for quote, start, end, _ in listings]})
    page = " ".join(quote + status for quote, _, _, status in listings)
    opts = _shortlist("Find flights departing Boston to Austin 1/14/2027, excluding red-eyes", selected, {url: page})
    assert len(opts) == expected


@pytest.mark.parametrize(("text", "intent"), [
    ("Find a hotel near me", TurnIntent.TRAVEL_DIRECTIONS),
    ("Show me how to train for a marathon", TurnIntent.NAMED_LIST),
    ("Find flights from San Francisco to Austin", TurnIntent.MULTI_STEP_RESEARCH),
])
def test_trip_routing_respects_other_intents(monkeypatch, text, intent):
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    settings = SimpleNamespace(intent_router_mode="deterministic")
    route = asyncio.run(resolve_turn_route(text, settings))
    assert route.turn_intent == intent
    assert research_turn.user_message_requests_research_turn(text) == (intent == TurnIntent.MULTI_STEP_RESEARCH)


def test_trip_planning_defaults_off(monkeypatch):
    monkeypatch.delenv("HEARTH_NB_TRIP_PLANNING_ENABLED", raising=False)
    assert not research_turn.user_message_requests_research_turn("Find flights from San Francisco to Austin")


def test_fetched_listing_and_local_ranking_preferences(monkeypatch, tmp_path):
    url = "https://cedar-hotel.example/austin"
    quote = "Cedar Hotel in downtown Austin, 2027-01-07 15:00 to 2027-01-10 11:00, $155 per night."

    async def no_network_egress(_tool, _hosts, run):
        return await run()

    monkeypatch.setattr(research_turn, "_run_with_web_egress", no_network_egress)
    plan = AsyncMock(return_value=["downtown Austin hotel prices"])
    search = AsyncMock(return_value=url)
    http = AsyncMock(return_value=HttpsFetchResult(ok=True, text=quote))
    monkeypatch.setattr(research_turn, "_plan_sub_questions", plan)
    monkeypatch.setattr(research_turn, "_search_step", search)
    monkeypatch.setattr(research_turn, "fetch_https_page_result", http)
    store = hearth_db_store(tmp_path)
    for key, value in {"airline": "Amber", "flight_seat": "aisle", "hotel_budget": "$200", "grocery_budget": "$100"}.items():
        store.set_preference(key, value)
    selected = TripSelection.model_validate({"options": [{"transport": [], "hotel": {
        "url": url, "quote": quote, "start": "2027-01-07T15:00:00-06:00", "end": "2027-01-10T11:00:00-06:00",
    }}]})
    rank = AsyncMock(return_value=selected)
    monkeypatch.setattr("hearth_nb.research_ollama.ollama_json_chat", rank)

    result = asyncio.run(research_turn.run_research_turn(
        "Find a hotel near downtown Austin 2027-01-07 to 2027-01-10.", settings=SimpleNamespace(data_dir=tmp_path),
    ))

    http.assert_awaited_once()
    assert result.ok and result.reply == f"Option 1\n{quote}\n{url}"
    rank_context = rank.await_args.kwargs["user"]
    for value in ("Amber", "aisle", "$200"):
        assert value in rank_context
        assert value not in plan.await_args.args[0]
        assert value not in search.await_args.args[0]
    assert "$100" not in rank_context
