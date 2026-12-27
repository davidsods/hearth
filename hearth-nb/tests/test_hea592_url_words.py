"""HEA-592: words inside a web address never choose the feature that answers."""

import pytest

from hearth_nb.action_verify import ToolResultRecord, stub_capability_template, verify_claimed_actions
from hearth_nb.browser.request_words import request_words
from hearth_nb.turn_policy import route_turn

FEATURES = ("LISTS", "REMINDERS", "CALENDAR_READ", "CALENDAR_WRITE", "MAIL_READ", "BRIEFING", "WEATHER", "CONTACTS")
PATHS = (
    "tickets/list", "groceries/list", "delete/list", "reminders", "calendar", "my/calendar/today", "notes", "files",
    "documents/report.pdf", "email", "inbox", "briefing", "weather/today",
)


@pytest.fixture(autouse=True)
def features(monkeypatch):
    for name in FEATURES:
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("prompt", [
    "Use your browser to open http://127.0.0.1:8123/{} and summarize it.",
    "Open site.example/{} in your browser",
])
def test_browser_request_keeps_the_browser(prompt, path):
    route = route_turn(prompt.format(path))
    assert route.turn_intent.value == "web_research"
    assert "browser_open" in route.tool_allowlist


@pytest.mark.parametrize("path", PATHS)
def test_plain_link_is_read_as_a_page(path):
    assert route_turn(f"Open https://site.example/{path}").turn_intent.value == "web_research"


@pytest.mark.parametrize("prompt,intent", [
    ("Add https://site.example/a to my shopping list", "named_list"),
    ("Add https://site.example/calendar to my shopping list", "named_list"),
    ("Put https://site.example/list on my calendar Tuesday 3pm", "calendar_write"),
])
def test_words_outside_the_address_still_count(prompt, intent):
    assert route_turn(prompt).turn_intent.value == intent


def test_browser_off_is_unchanged(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "0")
    prompt = "Open https://site.example/tickets/list."
    assert request_words(prompt) == prompt


@pytest.mark.parametrize("text,words", [
    ("Open https://site.example/list, then stop.", "Open https://page.example, then stop."),
    ("Open calendar.site.example in your browser", "Open page.example in your browser"),
    ("Open todo-list.pdf in your browser", "Open todo-list.pdf in your browser"),
    ("Read notes.site.example/list", "Read notes.site.example/list"),  # no scheme and no browser named
    ("Email sam@site.example about the list", "Email sam@site.example about the list"),
])
def test_only_addresses_are_replaced(text, words):
    assert request_words(text) == words


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("enabled", ["0", "1"])
def test_page_answer_is_not_replaced(monkeypatch, path, enabled):
    for name in FEATURES:  # Off: the answer used to become "I can't read your calendar yet".
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", enabled)
    prompt = f"Use your browser to open https://site.example/{path} and summarize it."
    opened = ToolResultRecord(
        name="browser_open", status="ok",
        content=f"Opened https://site.example/{path}\n\nThe fictional orchard opens at nine and sells pears.",
    )
    reply = "The fictional orchard opens at nine and sells pears."
    assert stub_capability_template(prompt, tool_results=[opened]) is None
    assert verify_claimed_actions(prompt, reply, tool_results=[opened]) == reply
