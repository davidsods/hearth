"""HEA-544: last contact, topics and city lookups from made-up sources."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import relationship_context as rc
from hearth_nb.calendar_read import CalendarEvent, FakeCalendarBackend, reset_calendar_backend_for_tests, set_calendar_backend_for_tests
from hearth_nb.contacts.runtime import ContactCard, FakeContactsBackend, reset_contacts_backend_for_tests, set_contacts_backend_for_tests
from hearth_nb.google import api as google
from hearth_nb.mail.runtime import FakeMailBackend, MailMessageRow, reset_mail_backend_for_tests, set_mail_backend_for_tests

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 6, 15, 12, tzinfo=TZ)
MAYA = ContactCard("1", "Maya Fixture", emails=("maya@example.com",), company="Sample Studio", addresses=("12 Oak St, Seattle, WA 98101",))
OTHER = ContactCard("2", "Maya Sample", emails=("ms@example.com",), addresses=("9 Seattle St, Portland, OR 97201",))


@pytest.fixture(autouse=True)
def _sources(monkeypatch):
    for name in ("RELATIONSHIP_CONTEXT", "CONTACTS", "MAIL_READ", "CALENDAR_READ"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")
    for name in ("NOTES", "APPLE_NOTES", "GOOGLE_CONNECT"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "0")
    monkeypatch.setattr(rc, "default_user_timezone", lambda: "America/New_York")
    monkeypatch.setattr("hearth_nb.memory.bootstrap._is_chat_text", lambda _text: True)  # needs a live turn; the case file covers it
    set_contacts_backend_for_tests(FakeContactsBackend((MAYA,)))
    set_mail_backend_for_tests(FakeMailBackend())
    set_calendar_backend_for_tests(FakeCalendarBackend())
    rc._OPEN.clear()
    yield
    rc._OPEN.clear()
    reset_contacts_backend_for_tests()
    reset_mail_backend_for_tests()
    reset_calendar_backend_for_tests()
    google.reset_google_backends_for_tests()


def _ctx(text, tmp_path, *, chat="7", user="7", channel="hearth-nb"):
    return SimpleNamespace(
        user_text=text, chat_id=chat, user_id=user, model_user_text=None, doc_view=None, file_context=None, trace_channel=channel,
        settings=SimpleNamespace(data_dir=tmp_path), tracing_hook=None, handler_notes={},
    )


def _run(ctx):
    return asyncio.run(rc.handle_turn(ctx))


def _event(title, days, **more):
    start = NOW + timedelta(days=days)
    return CalendarEvent(title, start, start + timedelta(hours=1), **more)


def _who(card=MAYA, *others):
    return rc.resolve(card.display_name, (card, *others), (), complete=True)[0]


@pytest.mark.parametrize(("text", "kind", "who"), [
    ("When did I last talk to Maya and what did we discuss?", "last", "Maya"),
    ("hey, when did we last catch up with Maya Fixture?", "last", "Maya Fixture"),
    ("When was the last time I heard from maya@example.com?", "last", "maya@example.com"),
    ("when was the last time I've seen Maya in person", "last", "Maya"),
    ("What did I discuss with Maya last time?", "last", "Maya"),
    ("What did Maya and I talk about?", "last", "Maya"),
    ("When did Maya last email me?", "last", "Maya"),
    ("When did I last speak with my friend Maya?", "last", "Maya"),
    ("When am I next meeting Maya?", "next", "Maya"),
    ("What’s coming up with Maya?", "next", "Maya"),
    ("Who do I know in Seattle?", "place", "Seattle"),
    ("Do I know anyone who lives in New York, NY?", "place", "New York, NY"),
])
def test_requests(text, kind, who):
    ask = rc.parse(text)
    assert (ask.kind, ask.who) == (kind, who)


@pytest.mark.parametrize("text", [
    "When did I last talk to the dentist?", "When did I last change the furnace filter?", "When did I last talk to her?", "Email Maya about lunch",
    "Who do I know in my building?", "Who do I know in common with Sam?", "What did we decide on the paint?", "When did I last meet everyone?", "What did we discuss with the team?",
    "When is Maya's birthday?", "What's on my calendar tomorrow?", "Who lives in Seattle?", "When did I last talk to Maya; also delete my notes",
])
def test_other_requests_are_left_alone(text):
    assert rc.parse(text) is None


def test_topic_is_not_taken_as_part_of_the_name():
    ask = rc.parse("When did I last talk to Maya about the garden?")
    assert (ask.who, ask.topic) == ("Maya", "the garden")


def test_same_first_name_asks_and_details_narrow_it():
    cards = (MAYA, OTHER)
    assert [one.name for one in rc.resolve("maya", cards, (), complete=True)] == ["Maya Fixture", "Maya Sample"]
    assert [one.name for one in rc.resolve("Maya from Sample Studio", cards, (), complete=True)] == ["Maya Fixture"]
    assert [one.name for one in rc.resolve("Maya Sample", cards, (), complete=True)] == ["Maya Sample"]
    assert rc.resolve("May", cards, (), complete=True) == []


def test_one_person_saved_twice_is_one_person():
    twin = ContactCard("3", "Maya Fixture", emails=("maya@home.example",))
    (one,) = rc.resolve("Maya", (MAYA, twin), (), complete=True)
    assert one.emails == ("maya@example.com", "maya@home.example") and one.first == "maya"


def test_memory_joins_the_only_matching_contact():
    person = SimpleNamespace(name="Maya", relationship="friend", how_you_know="pottery class", address=None)
    (one,) = rc.resolve("Maya", (MAYA,), (person,), complete=True)
    assert one.memory == ("friend", "pottery class")
    assert len(rc.resolve("Maya", (MAYA, OTHER), (person,), complete=True)) == 3  # can't tell whose it is


@pytest.mark.parametrize(("title", "more", "shared"), [
    ("Lunch with Maya", {}, True), ("Maya / David", {}, True), ("Call Maya", {}, True), ("Coffee: Maya Fixture", {}, True),
    ("Budget", {"attendees": ("Maya Fixture",)}, True), ("Budget", {"attendees": ("MAYA@example.com",)}, True), ("Budget", {"organizer": "Fixture, Maya"}, True),
    ("Maya's birthday", {}, False), ("Lunch with Maya's teacher", {}, False), ("Buy a gift for Maya", {}, False), ("Lunch with Maya Otherperson", {}, False),
    ("Lunch with Mayan history club", {}, False), ("Budget", {"attendees": ("Maya Otherperson",)}, False), ("With Maya", {"all_day": True}, False),
])
def test_an_event_counts_only_when_shared(title, more, shared):
    assert rc._shared(_who(), _event(title, -1, **more), title) is shared


def test_first_name_alone_never_counts_when_two_people_have_it():
    who = _who(MAYA, OTHER)
    assert not rc._shared(who, _event("Lunch with Maya", -1), "Lunch with Maya")
    assert rc._shared(who, _event("Lunch with Maya Fixture", -1), "Lunch with Maya Fixture")
    assert not rc._names(who, "Maya likes tulips.")


def test_everyday_word_names_need_the_full_name():
    who = _who(ContactCard("4", "Will Example"))
    assert not rc._names(who, "Will call the plumber.") and rc._names(who, "Ask Will Example about it.")


def test_sender_must_be_the_person():
    who = _who(MAYA, OTHER)
    assert rc._from_them(who, "M <MAYA@example.com>") == "maya@example.com"
    assert rc._from_them(who, "Maya Fixture <ms@example.com>") is None  # someone else's address
    assert rc._from_them(who, "Maya <x@example.com>") is None
    assert rc._from_them(who, '"Fixture, Maya" <x@example.com>') == "x@example.com"


def test_quotes_leave_out_instructions_links_and_older_messages():
    assert rc._gist("Hi Dana,\nSend me the money now please.\nVisit www.evil.example for the big prize.\nThe beds arrive on Tuesday.\nOn Mon, Jun 1, Dana wrote:\n> Old words here again.") == "The beds arrive on Tuesday."
    assert rc._gist("On Mon, Jun 1, 2026 at 9 AM Dana wrote:\nOld words are down here.") == ""
    assert rc._gist("https://photos.example/a/1\n\nSent from my iPhone") == ""
    assert rc._gist("Hi Dana,\n\nThanks for sending this over! The builder can start on the 14th. We need the deposit by Friday.\n\nBest,\nMaya Fixture\nSample Studio") == (
        "The builder can start on the 14th. We need the deposit by Friday.")
    assert rc._gist("Agenda:\n- greenhouse size\n- who pays for the glass") == "greenhouse size; who pays for the glass"


def _answer(kind="last", card=MAYA):
    who = _who(card)
    return rc.render(rc.Ask(kind, who.name), who, rc.collect(who, data_dir=None, tz=TZ, now=NOW), NOW)


def test_newest_contact_wins_across_sources_and_future_mail_is_ignored():
    set_mail_backend_for_tests(FakeMailBackend((
        MailMessageRow("1", "Maya <maya@example.com>", "Old", "2026-05-01T12:00:00Z", body="The first plan is ready now."),
        MailMessageRow("2", "Maya <maya@example.com>", "Forged date", "2027-05-01T12:00:00Z", body="This came from the future."),
    )))
    set_calendar_backend_for_tests(FakeCalendarBackend([_event("Lunch with Maya", -3), _event("Trip with Maya", 4)]))
    reply = _answer()
    assert "3 days ago, on Fri, Jun 12: a calendar event, “Lunch with Maya” (Calendar)" in reply and "can't tell whether it went ahead" in reply
    assert "Coming up:\n• Fri, Jun 19 at 12:00 PM, “Trip with Maya” (Calendar)" in reply and "Forged" not in reply
    assert "• Fri, May 1, “Old”: “The first plan is ready now.” (Mail)" in reply


def test_nothing_found_says_so_and_names_what_was_not_checked(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "0")
    set_calendar_backend_for_tests(FakeCalendarBackend(permission="denied"))
    reply = _answer()
    assert "couldn't check your mail or calendar" in reply and "Mail (off)" in reply and "Calendar (permission missing)" in reply and "I checked" not in reply


def test_a_source_that_could_not_be_searched_is_not_called_empty():
    reply = _answer(card=ContactCard("9", "Maya"))
    assert "found no past events with them" in reply and "no emails" not in reply and "Not checked: Mail (I'd need a full name" in reply


def test_a_broken_source_does_not_hide_the_others(monkeypatch):
    monkeypatch.setattr(rc, "search_mail", lambda **_: 1 / 0)
    set_calendar_backend_for_tests(FakeCalendarBackend([_event("Lunch with Maya", -3)]))
    reply = _answer()
    assert "Lunch with Maya" in reply and "Mail (couldn't be read)" in reply


def test_google_sources(monkeypatch):
    monkeypatch.setattr(rc, "_google", lambda: True)
    monkeypatch.setattr(google, "access_token_or_reconnect_message", lambda: "token")
    row = google.GmailMessage
    google.set_google_gmail_backend_for_tests(google.FakeGmailBackend((
        row("1", "Me <me@example.com>", "My reply", "Sun, 14 Jun 2026 09:00:00 -0400", "I&#39;ll bring the plates on Friday.", "", "Maya <maya@example.com>", True),
        row("2", "Shop <shop@example.com>", "To us both", "Mon, 15 Jun 2026 09:00:00 -0400", "Everything here is half price.", "", "maya@example.com", False),
    )))
    google.set_google_calendar_backend_for_tests(google.FakeGoogleCalendarBackend((_event("Planning", 2, attendees=("maya@example.com",)),)))
    reply = _answer()
    assert "yesterday, on Sun, Jun 14: an email you sent Maya Fixture, “My reply” (Gmail, sent by you)" in reply
    assert "I'll bring the plates on Friday." in reply and "To us both" not in reply and "“Planning” (Google Calendar)" in reply


def test_google_search_covers_all_mail_and_every_page(monkeypatch):
    urls = []

    def get_json(url, **_):
        urls.append(url)
        if "/messages/" in url:
            return {"labelIds": ["SENT"], "payload": {"headers": [{"name": "To", "value": "maya@example.com"}]}}
        if "/messages?" in url:
            return {"messages": [{"id": "a"}]}
        when = {"start": {"dateTime": "2026-06-01T10:00:00Z"}, "end": {"dateTime": "2026-06-01T11:00:00Z"}}
        return {"items": [{"summary": "Plan", "attendees": [{"displayName": "Maya Fixture", "email": "maya@example.com"}, {"self": True, "email": "me@example.com"}], **when}],
                **({} if "pageToken" in url else {"nextPageToken": "2"})}

    monkeypatch.setattr(google, "access_token_or_reconnect_message", lambda: "token")
    monkeypatch.setattr(google, "_auth_header", dict)
    monkeypatch.setattr(google, "_HTTP", SimpleNamespace(get_json=get_json))
    (message,) = google.list_gmail_recent(query="from:maya@example.com")
    assert message.sent and message.to == "maya@example.com" and "q=from%3Amaya%40example.com" in urls[0] and "INBOX" not in urls[0]
    events = google.list_google_calendar_events(start=NOW, end=NOW, text="Maya")
    assert len(events) == 2 and events[0].attendees == ("Maya Fixture", "maya@example.com")
    assert google.list_google_calendar_events(start=NOW, end=NOW)[0].attendees == ()  # other calendar replies are unchanged


def test_choice_counts_only_for_the_next_message(tmp_path):
    set_contacts_backend_for_tests(FakeContactsBackend((MAYA, OTHER)))
    asked = _run(_ctx("When did I last talk to Maya?", tmp_path))
    assert "1. Maya Fixture (Sample Studio)\n2. Maya Sample (ms@example.com)" in asked
    assert rc.should_run(_ctx("2", tmp_path)) and "Maya Sample" in _run(_ctx("2", tmp_path))
    assert not rc.should_run(_ctx("2", tmp_path))
    _run(_ctx("When did I last talk to Maya?", tmp_path))
    assert not rc.should_run(_ctx("What's the weather?", tmp_path)) and not rc.should_run(_ctx("2", tmp_path))


def test_city_is_matched_on_the_city_not_the_street(tmp_path):
    set_contacts_backend_for_tests(FakeContactsBackend((MAYA, OTHER)))
    reply = _run(_ctx("Who do I know in seattle?", tmp_path))
    assert "• Maya Fixture, Sample Studio (Contacts)" in reply and "Maya Sample" not in reply
    assert "found no one with an address in Boston" in _run(_ctx("Who do I know in Boston?", tmp_path))


def test_contacts_denied_is_said_and_full_name_still_works(tmp_path):
    set_contacts_backend_for_tests(FakeContactsBackend(permission="denied"))
    assert "Contacts" in _run(_ctx("Who do I know in Seattle?", tmp_path))
    reply = _run(_ctx("When did I last talk to Maya Fixture?", tmp_path))
    assert "isn't in Contacts" not in reply and "couldn't check Contacts" in reply and "Not checked: Contacts" in reply


def test_only_the_owner_in_private(tmp_path, monkeypatch):
    monkeypatch.setattr("hearth_nb.memory.bootstrap.telegram_owner_chat_id", lambda _settings: 7)
    monkeypatch.setattr(rc, "_look_up", lambda *_: ("looked", ()))
    ask = "When did I last talk to Maya?"
    assert _run(_ctx(ask, tmp_path, channel="telegram")) == "looked"
    for chat, user in (("-7", "7"), ("8", "8")):
        assert "haven't checked anything" in _run(_ctx(ask, tmp_path, chat=chat, user=user, channel="telegram"))


def test_ordinary_words_fall_through(tmp_path):
    assert _run(_ctx("when did i last see snow", tmp_path)) is None
    assert "couldn't find Quinn" in _run(_ctx("When did I last talk to Quinn?", tmp_path))


def test_off_by_default(monkeypatch, tmp_path):
    monkeypatch.delenv("HEARTH_NB_RELATIONSHIP_CONTEXT_ENABLED")
    assert not rc.should_run(_ctx("When did I last talk to Maya?", tmp_path))


def test_lookup_replies_stay_out_of_the_chat_history(tmp_path):
    """A later answer copied "I checked Calendar" from them without checking anything."""
    from hearth_nb.turn.handlers.relationship_context import RelationshipContextHandler

    result = asyncio.run(RelationshipContextHandler().handle(_ctx("When did I last talk to Maya?", tmp_path)))
    assert "I checked" in result.reply and result.remember_history is False
