"""Fixed preference phrases (HEA-119) parsed without a model."""

from __future__ import annotations

from hearth_daemon.preference_intent import (
    match_preference_phrase,
    preference_preempts_notebook,
)
from hearth_daemon.session import maybe_extract_preference


def test_live_like_and_prefer_phrases() -> None:
    assert maybe_extract_preference("remember that I like oolong tea") == (
        "likes",
        "oolong tea",
    )
    assert maybe_extract_preference("Remember that I like oolong tea") == (
        "likes",
        "oolong tea",
    )
    assert maybe_extract_preference("remember I prefer oolong tea") == (
        "preference",
        "oolong tea",
    )
    assert maybe_extract_preference("I like oolong tea, remember that") == (
        "likes",
        "oolong tea",
    )
    assert maybe_extract_preference("I prefer dark mode, remember that") == (
        "preference",
        "dark mode",
    )
    assert maybe_extract_preference("please remember that I like oolong tea") == (
        "likes",
        "oolong tea",
    )


def test_favorite_note_is_a_preference_not_a_generic_note() -> None:
    hit = match_preference_phrase("note that my favorite tea is oolong")
    assert hit is not None
    assert (hit.key, hit.value) == ("favorite_tea", "oolong")
    assert preference_preempts_notebook("note that my favorite tea is oolong")
    assert preference_preempts_notebook("Note that my favorite tea is oolong.")
    assert not preference_preempts_notebook("Note that the wifi code is in the drawer")
    assert match_preference_phrase("Note that the wifi code is in the drawer") is None


def test_existing_remember_patterns_stay() -> None:
    assert maybe_extract_preference("Remember that I prefer dark mode") == (
        "preference",
        "dark mode",
    )
    assert maybe_extract_preference("My preferred name is David") == (
        "preferred_name",
        "David",
    )
    assert maybe_extract_preference("remember that my timezone is UTC") == (
        "timezone",
        "UTC",
    )
    assert maybe_extract_preference("Remember that my favorite color is green") == (
        "favorite_color",
        "green",
    )
    assert maybe_extract_preference("what's the weather?") is None
    assert maybe_extract_preference("Remember my preference: favorite_color is") is None
    assert maybe_extract_preference("remember something for later") is None


def test_person_phrase_does_not_preempt_the_notebook() -> None:
    assert not preference_preempts_notebook("remember that my sister is Maya")
    assert not preference_preempts_notebook("my sister is Maya")
