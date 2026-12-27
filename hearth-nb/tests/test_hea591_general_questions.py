"""HEA-591: "How does email work?" is answered; "What's on my calendar?" still says it can't look."""

from __future__ import annotations

import time

import pytest

from hearth_nb.action_verify import (
    MSG_STUB_CALENDAR,
    MSG_STUB_EMAIL,
    MSG_STUB_REMINDER,
    stub_capability_template,
    verify_claimed_actions,
)
from hearth_nb.general_question import user_message_is_general_topic_question
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.turn_policy import user_message_requests_stub_capability

GENERAL = [
    "What is the Gregorian calendar? Answer in one or two sentences.",
    "How does email work? Keep it short, please.",
    "Please answer in plain English. How does email work?",
    "How does email work? Explain it like I'm five. Thanks!",
    "What is an advent calendar? No more than 20 words.",
    "How does email work?",
    "How do reminders work on iPhone?",
    "How do shared calendars work?",
    "What is the Gregorian calendar?",
    "Why do calendar apps show week numbers?",
    "What does CC mean in an email header?",
    "Explain how the lunar calendar works.",
    "Who invented the Gregorian calendar?",
    "How do I share a calendar in Outlook?",
    "How do I turn off reminder sounds on my iPhone?",
    "What's the difference between email and chat?",
    "Is email secure?",
    "Why does the Mayan calendar end in 2012?",
    "What is an advent calendar?",
    "Which countries use the Hijri calendar?",
    "Tell me about the history of the calendar.",
    "Write a poem about an advent calendar",
    "What is a good email subject line for a complaint?",
    "When was email invented?",
    "How long does email take to arrive?",
    "why is email so slow sometimes",
    "How did the Julian calendar work?",
    "what is spam email?",
    "Explain what an email header is",
    "How do I set up a shared calendar on Android?",
    "How does email encryption work?",
    "Can you explain how email works?",
    "What's the best email app for a Mac?",
    "What is the purpose of a calendar?",
    "Why are calendars twelve months long?",
    "How secure is email?",
    "How do people archive emails in Gmail?",
    "tell me a joke about calendars",
    "What does BCC mean in email?",
    "How often do Islamic calendar months change?",
    "How does email filtering work?",
    "why do email attachments have size limits",
    "What is the Julian calendar?",
    "Why is the Gregorian calendar used worldwide?",
    "What is phishing email?",
    "How do I mute reminders on Android?",
    "Who introduced the Julian calendar?",
    "Is email reliable?",
    "Explain what a shared calendar is.",
    "How long do emails take to deliver?",
    "What does IMAP mean?",
    "Why do emails go to spam?",
    "Why do emails keep bouncing?",
]
# Needs the person's own data, or asks for something to be done.
OWN_DATA_OR_ACTION = [
    "How does email work? Reply to Sam in two sentences.",
    "How does email work? Answer Sam in one sentence.",
    "What is the Gregorian calendar? Keep it on mine.",
    "How does email work? Make it a reminder.",
    "Answer in one sentence.",
    "Thanks!",
    "Email Sam the notes",
    "Remind me at 5 to call mom",
    "What's on my calendar?",
    "What is on the calendar tomorrow?",
    "What's the calendar look like Friday?",
    "How does the calendar look on Friday?",
    "How about a reminder at 5?",
    "Can you email Sam?",
    "Do you have calendar access?",
    "How do I set a reminder?",
    "How do I send an email?",
    "Why can't you read my calendar?",
    "Is there anything on the calendar today?",
    "When is the next event on the calendar?",
    "What reminders do I have?",
    "Which reminders are due?",
    "Tell me what is on the calendar",
    "How does email work? Email Sam the notes.",
    "What is the newest email from Sam?",
    "What does the email from Sam say?",
    "Who emailed me?",
    "Did Sam email me back?",
    "Search my email for the invoice",
    "Explain the email from Sam",
    "Summarize the latest email from the bank",
    "How many calendar events are there this week?",
    "What email did I get today?",
    "Is the dentist on the calendar?",
    "How do calendars work, and remind me at 5 to buy one",
    "What does Sam's email say?",
    "Describe today's calendar",
    "Tell me the reminders for today",
    "How do I get you to read my calendar?",
    "Compare my calendar and hers",
    "What are the best times on the calendar?",
    "What is email from the bank about?",
    "Why is email from Sam marked urgent?",
    "Why are reminders firing at 3am?",
    "Why did reminders stop?",
    "How do reminders look for Friday?",
    "what's a good time on the calendar for lunch with Sam?",
    "What's a good reminder for tomorrow?",
    "What does the calendar say",
    "What does Tuesday calendar say",
    "How do I send Sam an email on my phone?",
    "How do I add lunch to the calendar on my iPhone?",
    "How do I find Sam's email in Gmail?",
    "Tell me why email Sam sent was late",
    "Which people emailed about the calendar?",
    "Which people are on the calendar invite?",
    "What is the difference between the two calendar events on Friday?",
    "How does email work and did Sam reply?",
    "How does calendar for Friday look?",
    "Why is calendar empty?",
    "Why are calendars showing two dentists?",
    "What is a good email to send Sam?",
    "Write a poem about spring and email it to Sam",
    "Tell me a joke about calendars then set a reminder for 5",
    "How do calendars work? What is on Friday's?",
    "What is calendar for Friday?",
    "How does email to Sam read?",
    "What's the best email I got?",
    "How does email look?",
    "How do I check calendar in Google?",
    "Is email private if Sam sends it?",
    "What's the history on the calendar?",
    "What does email say?",
    "What does calendar have?",
    "Why does calendar say dentist?",
    "How long is calendar meeting?",
    "Explain why calendar says dentist at 3",
    "How does email count look",
    "How do calendars compare for tuesday",
    "What is a good slot on a calendar for dentist?",
    "How long is an email thread with bob?",
    "How often do emails from bob come",
    "What is the meaning of the email bob wrote?",
    "What does bob mean in the email?",
    "How do I snooze reminders on Hearth?",
    "How do emails read from yesterday?",
    "What is the history of emails with bob?",
    "What is a typical week on calendar?",
    "What does Bob's reminder mean?",
    "Is email free of new messages?",
]


@pytest.mark.parametrize("question", GENERAL)
def test_a_general_question_is_not_a_tool_request(question: str) -> None:
    assert user_message_is_general_topic_question(question)
    assert not user_message_requests_stub_capability(question)
    assert stub_capability_template(question, tool_results=[]) is None


@pytest.mark.parametrize("question", OWN_DATA_OR_ACTION)
def test_a_request_or_a_question_about_own_data_is_never_general(question: str) -> None:
    assert not user_message_is_general_topic_question(question)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Email Sam the notes", MSG_STUB_EMAIL),
        ("Remind me at 5 to call mom", MSG_STUB_REMINDER),
        ("What's on my calendar?", MSG_STUB_CALENDAR),
        ("How does email work? Email Sam the notes.", MSG_STUB_EMAIL),
        ("Why is calendar empty?", MSG_STUB_CALENDAR),
    ],
)
def test_a_real_request_still_gets_the_plain_sentence(question: str, expected: str) -> None:
    assert verify_claimed_actions(question, "Sure, all done.", tool_results=[]) == expected


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        ("How does email work?", "Your mail app hands the message to a server, which passes it on."),
        ("How do reminders work on iPhone?", "Once a reminder is set, the phone alerts you then."),
        ("How do shared calendars work?", "Once accepted, the event is on your calendar."),
        ("What is the Gregorian calendar?", "It is the calendar most countries use."),
    ],
)
def test_the_answer_to_a_general_question_is_kept(question: str, answer: str) -> None:
    assert verify_claimed_actions(question, answer, tool_results=[]) == answer


def test_a_false_claim_on_a_general_question_is_still_replaced() -> None:
    question = "How do reminders work on iPhone?"
    reply = "I set the reminder for 5."
    assert verify_claimed_actions(question, reply, tool_results=[]) == MSG_STUB_REMINDER


def test_a_general_question_is_not_routed_as_a_missing_feature() -> None:
    assert classify_turn_intent("What is the Gregorian calendar?") is not TurnIntent.STUB_CAPABILITY
    assert classify_turn_intent("What's on my calendar?") is TurnIntent.STUB_CAPABILITY


def test_long_text_is_checked_quickly() -> None:
    started = time.perf_counter()
    for text in ("how does email " + "shared calendars and the " * 4000, "so and " * 10000, "in one or two " * 5000 + "x"):
        user_message_is_general_topic_question(text)
    assert time.perf_counter() - started < 5
