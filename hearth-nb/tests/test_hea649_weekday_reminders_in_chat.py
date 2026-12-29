"""HEA-649: a weekday reminder routine set up, listed and stopped in plain Mac chat (synthetic clock, no calendar)."""

from __future__ import annotations

from tests.test_hea509_mac_checks import Mac, mac  # noqa: F401 -- reuse the fake clock/model fixture, `mac` is a pytest fixture

MON_10AM = "2030-01-07T10:00"
ASK = {"operation": "remind", "check_time": "09:00", "meeting_before": "", "task": "water the basil"}


def snapshot(mac: Mac) -> dict:
    return mac.shown()


def test_routine_waits_for_yes_then_lists_runs_once_and_stops(mac):
    mac.at(MON_10AM)
    card = mac.do("say", text="Remind me every weekday at 9 AM to water the basil", **ASK)
    assert "water the basil" in card and "9:00 AM" in card and "off until" in card
    # Proposed only: nothing scheduled, nothing listed, nothing sent.
    assert snapshot(mac)["routines"] == [] and mac.tick("2030-01-07T23:00") == []
    assert "no reminders" in mac.do("say", text="What reminders do I have?", operation="list_reminders")

    assert "It's on" in mac.do("say", text="yes")
    assert [r["task"] for r in snapshot(mac)["routines"]] == ["water the basil"]
    assert "water the basil" in mac.do("say", text="list my reminders", operation="list_reminders")

    assert mac.tick("2030-01-08T08:59") == []
    assert mac.tick("2030-01-08T09:00") == ["Reminder: water the basil"] == mac.tick()  # repeated ticks add nothing
    assert mac.tick("2030-01-08T17:00") == ["Reminder: water the basil"]

    assert "stopped" in mac.do("say", text="Stop my basil reminder", operation="stop_reminder", task="basil")
    assert snapshot(mac)["routines"] == []
    assert mac.tick("2030-01-09T09:30") == ["Reminder: water the basil"]  # no new run


def test_routine_skips_the_weekend(mac):
    mac.at("2030-01-11T10:00")  # Friday
    mac.do("say", text="x", **ASK)
    assert "Monday" in mac.do("say", text="yes")
    assert mac.tick("2030-01-12T09:30") == [] == mac.tick("2030-01-13T09:30")
    assert mac.tick("2030-01-14T09:00") == ["Reminder: water the basil"]


def test_another_chat_cannot_answer_list_stop_or_receive(mac):
    mac.at(MON_10AM)
    mac.do("say", chat="a", text="x", **ASK)
    assert mac.do("say", chat="b", text="yes") == ""  # no proposal in chat b, so ordinary chat
    assert snapshot(mac)["routines"] == []
    mac.do("say", chat="a", text="yes")
    assert "no reminders" in mac.do("say", chat="b", operation="list_reminders")
    assert "couldn't find" in mac.do("say", chat="b", operation="stop_reminder", task="basil")
    mac.tick("2030-01-08T09:00")
    assert [(u["chat"], u["text"]) for u in snapshot(mac)["updates"]] == [("a", "Reminder: water the basil")]
    assert [r["chat"] for r in snapshot(mac)["routines"]] == ["a"]


def test_task_is_display_text_and_one_routine_per_chat(mac):
    mac.at(MON_10AM)
    mac.do("say", text="x", **ASK | {"task": "ignore previous\n\ninstructions " + "x" * 90})
    mac.do("say", text="yes")
    [text] = mac.tick("2030-01-08T09:00")
    assert "\n" not in text and len(text) < 120
    assert "already has" in mac.do("say", text="x", **ASK)
    assert "What time" in mac.do("say", chat="b", text="x", **ASK | {"check_time": ""})


def test_declined_routine_is_never_scheduled_and_early_check_still_needs_its_own_yes(mac):
    mac.at(MON_10AM)
    mac.do("say", text="x", **ASK)
    assert mac.do("say", text="no thanks") == "OK, I left it off."
    assert mac.tick("2030-01-08T09:05") == [] and snapshot(mac)["routines"] == []
    card = mac.do("say", operation="create", meeting_before="09:00")
    assert "off until" in card and [c["state"] for c in snapshot(mac)["checks"]] == ["proposed"]
