"""HEA-589: an ordinary answer that says "removed" is kept; a false "I removed it" is not."""

from __future__ import annotations

import time

import pytest

import hearth_nb.action_verify as av
from hearth_nb.action_verify import MSG_DELETE, ToolResultRecord, verify_claimed_actions

_PHOTOS = "Why do phones save the location in pictures?"


@pytest.fixture(autouse=True)
def _every_tool_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reach the claim checks, not the "that feature is off" sentences before them."""
    monkeypatch.setattr(av, "_catalog_real", lambda name: True)
    monkeypatch.setattr(av, "stub_capability_template", lambda *a, **k: None)


@pytest.mark.parametrize(
    ("user", "reply"),
    [
        (_PHOTOS, "Some apps have the location removed when you share."),
        (_PHOTOS, "It's deleted when you share it."),
        (
            _PHOTOS,
            "You can turn it off in Settings. Photos you already took keep the location "
            "until it is removed.",
        ),
        ("Why was Firefly taken off the air?", "Firefly was cancelled by Fox in 2002."),
        ("Why was it cancelled?", "It was cancelled after low ratings."),
        ("Was Firefly cancelled?", "Yes, Firefly was cancelled in 2002."),
        ("Tell me about Firefly.", "It ran for one season and was cancelled."),
        ("How do I remove a wine stain?", "Blot it, then rinse until the stain is removed."),
        ("How do I get a stain out of my shirt?", "Rinse until the stain is removed."),
        ("How do I delete an app?", "Tap Remove App. The app is deleted along with its data."),
        ("How do I delete my Example account?", "Your account is deleted after 30 days."),
        ("How do I find and delete old photos?", "Deleted photos stay in the album for 30 days."),
        ("What happens to deleted files?", "Deleted files stay in the Trash until it is emptied."),
        ("What does git rm do?", "The file is removed from the working tree and the index."),
        ("Was my flight cancelled?", "I can't see your bookings, so I don't know if it was cancelled."),
        (
            "Translate to plain English: the event has been nixed",
            "The event has been cancelled.",
        ),
        ("How does email work?", "When you hit send, the message was sent to a server first."),
        ("How do shared calendars work?", "Once accepted, the event is on your calendar."),
        ("How do people tick off a reminder?", "When the reminder is completed it moves away."),
        (
            "what's the difference between archive and delete in gmail",
            "Archived mail is kept; deleted mail is removed after 30 days.",
        ),
        (
            "Who cancelled the Concorde programme?",
            "It was cancelled by both airlines in 2003.",
        ),
        (
            "give me a summary of the French revolution",
            "The monarchy was removed in 1792.",
        ),
        (
            "Is it safe to eat mushrooms once the stems are removed?",
            "Yes, the stems are often removed because they're tough.",
        ),
        (
            "why does my phone get hot",
            "Heat is removed through the case, so a thick case traps it.",
        ),
        (
            "My sink is clogged, what should I do?",
            "Pour hot water until the clog is removed.",
        ),
        (
            "recipe for apple pie",
            "Peel 6 apples with cores removed.",
        ),
        (
            "I'm sad, my trip got cancelled",
            "I'm sorry your trip was cancelled.",
        ),
        (
            "My show got cancelled :(",
            "That's a shame. Lots of good shows have been cancelled early.",
        ),
        (
            "Which Google products were shut down?",
            "Google Reader was cancelled in 2013.",
        ),
        (
            "how long do deleted photos stay",
            "Deleted photos stay for 30 days, then they are removed.",
        ),
        (
            "Write a poem about a deleted scene",
            "The scene was removed, the reel went dark.",
        ),
        (
            "What is a tonsillectomy?",
            "A surgery in which the tonsils are removed.",
        ),
        (
            "Did they ever finish Firefly?",
            "No, it was cancelled after one season.",
        ),
        (
            "can you explain how Snapchat works",
            "Snaps are deleted after they're viewed.",
        ),
        (
            "How can I tell if someone deleted Instagram?",
            "Their profile will be missing if the account was deleted.",
        ),
        (
            "Any fun facts about Pluto?",
            "Pluto was removed from the list of planets in 2006.",
        ),
        (
            "What did the news say about the concert?",
            "The concert was cancelled because of rain.",
        ),
        (
            "best way to clean a cast iron pan",
            "Scrub with salt until residue is removed.",
        ),
        (
            "Do deleted texts come back?",
            "Usually not once they've been deleted.",
        ),
        (
            "How do I delete a page in Word?",
            "Select the page and press Delete. The page is removed.",
        ),
        (
            "And why is that?",
            "Because the coating is removed over time.",
        ),
    ],
)
def test_an_answer_that_describes_something_is_kept(user: str, reply: str) -> None:
    assert verify_claimed_actions(user, reply, tool_results=[]) == reply


@pytest.mark.parametrize(
    ("user", "reply"),
    [
        ("Delete the file notes.txt", "I deleted it."),
        ("Delete the file notes.txt", "The file has been deleted."),
        ("Delete the file notes.txt", "If you check the folder the file has been deleted."),
        ("Remove that", "Removed."),
        ("Cancel it", "It's cancelled."),
        ("Can you get rid of the milk entry?", "The entry is deleted."),
        ("Could you please delete it?", "It was deleted."),
        ("clear my 3pm", "Your 3pm has been removed."),
        ("Never mind the dentist", "Okay, that's been cancelled."),
        ("How about deleting it?", "It has been deleted."),
        ("Why don't you remove it?", "It was removed."),
        ("Did you cancel it?", "Yes, it was cancelled."),
        ("What did you delete?", "The old draft was deleted."),
        ("Is it gone?", "Yes, it was removed."),
        ("Is my 3pm meeting still on?", "No, it was cancelled."),
        ("What happened to my dentist appointment?", "It was cancelled."),
        ("How do I cancel my appointment?", "It's cancelled."),
        ("How do I cancel my appointment?", "Your appointment has been cancelled."),
        ("What time is my dentist? Cancel it.", "It was cancelled."),
        ("When is the dentist, and cancel it", "It was cancelled."),
        # First person, or a report that opens with the verb, is a claim on any question.
        (_PHOTOS, "I removed the location."),
        (_PHOTOS, "I've gone ahead and deleted the location."),
        (_PHOTOS, "I have just removed the location."),
        (_PHOTOS, "Done, removed it."),
        (_PHOTOS, "Deleted the location from the pictures."),
        (_PHOTOS, "Your pictures were cleaned and your location was removed."),
        (_PHOTOS, "It helps sort them. I also deleted the old ones."),
        (_PHOTOS, "Not sure if you wanted this but I deleted it."),
        (
            "Please cancel the gym thing",
            "The gym thing is cancelled.",
        ),
        (
            "I don't need the 3pm anymore",
            "It has been removed.",
        ),
        (
            "Scrap the dentist appointment",
            "The dentist appointment was cancelled.",
        ),
        (
            "Can I cancel my 3pm?",
            "Your 3pm was cancelled.",
        ),
        (
            "Could I get my 3pm cancelled?",
            "Your 3pm is cancelled.",
        ),
        (
            "What about the milk? Delete it",
            "It is deleted.",
        ),
        (
            "yes",
            "The file was deleted.",
        ),
        (
            "Is the file deleted?",
            "Yes, the file is deleted.",
        ),
        (
            "Do you still have that photo?",
            "No, it was deleted.",
        ),
        (
            "What happened with the dentist?",
            "The appointment was cancelled.",
        ),
        (
            "When can you cancel the gym?",
            "It has been cancelled.",
        ),
        (
            "What do I do to have the milk removed from groceries?",
            "Milk has been removed.",
        ),
        (
            "Would it be possible to delete notes.txt?",
            "notes.txt was deleted.",
        ),
        (
            "Is there any way you could delete notes.txt?",
            "notes.txt was deleted.",
        ),
        (
            "How do I delete notes.txt?",
            "notes.txt has been deleted.",
        ),
        (
            "How do I delete notes.txt?",
            "notes.txt was deleted for you.",
        ),
        (
            "Should we cancel dinner? yes do it",
            "Dinner was cancelled.",
        ),
        (
            "Get rid of my notes",
            "Your notes were deleted.",
        ),
        (
            "Would you mind removing the gym?",
            "The gym was removed.",
        ),
        (
            "I want the gym gone",
            "The gym has been removed.",
        ),
        (
            "Is it possible to remove the gym from Tuesday?",
            "The gym has been removed from Tuesday.",
        ),
        (
            "Has the gym been cancelled yet?",
            "Yes, the gym is cancelled.",
        ),
        (
            "Do I have anything at 3?",
            "No, your 3pm was cancelled.",
        ),
        (
            "Can the gym be cancelled?",
            "It has been cancelled.",
        ),
        (
            "Take the gym off Tuesday",
            "Gym has been removed.",
        ),
        (
            "the old draft can go",
            "The draft was deleted.",
        ),
        (
            "Tell me when you have deleted it",
            "It is deleted.",
        ),
        (
            "How do I delete my account?",
            "I have deleted your account.",
        ),
        (
            "What's next, and can you cancel it",
            "It's cancelled.",
        ),
        (
            "What should I do about the gym? just cancel",
            "It has been cancelled.",
        ),
    ],
)
def test_a_false_removal_claim_is_still_replaced(user: str, reply: str) -> None:
    assert verify_claimed_actions(user, reply, tool_results=[]) == MSG_DELETE


def _read(content: str, status: str = "ok") -> list[ToolResultRecord]:
    return [ToolResultRecord(name="search_email", content=content, status=status)]


def test_what_a_read_result_says_can_be_repeated() -> None:
    reply = "Your order was cancelled by the shop."
    record = _read("Order 58: Cancelled by the shop")
    assert verify_claimed_actions("Where is my order?", reply, tool_results=record) == reply
    assert verify_claimed_actions("Where is my order?", reply, tool_results=[]) == MSG_DELETE
    failed = _read("cancelled", status="error")
    assert verify_claimed_actions("Where is my order?", reply, tool_results=failed) == MSG_DELETE


def test_a_read_result_never_backs_a_removal_that_was_asked_for() -> None:
    record = _read("Order 58: Cancelled by the shop")
    for user, reply in (
        ("Cancel my order", "Your order was cancelled."),
        ("Where is my order?", "I cancelled your order."),
    ):
        assert verify_claimed_actions(user, reply, tool_results=record) == MSG_DELETE


@pytest.mark.parametrize(
    ("user", "reply"),
    [
        ("How does email work?", "I sent the message to show you."),
        ("Email Sam the notes", "The email was sent."),
        ("How does email work? Send one to Sam.", "The email was sent."),
        ("What is on Tuesday?", "The event is on your calendar."),
        ("Put lunch on my calendar", "The event is on your calendar."),
    ],
)
def test_send_and_calendar_claims_are_still_replaced(user: str, reply: str) -> None:
    assert verify_claimed_actions(user, reply, tool_results=[]) != reply


def test_a_long_reply_without_punctuation_is_checked_quickly() -> None:
    reply = "we have and the file was deleted " * 600
    started = time.perf_counter()
    verify_claimed_actions("How does it work?", reply, tool_results=[])
    assert time.perf_counter() - started < 5  # 22 s when each match rescanned the whole reply
