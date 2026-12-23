"""HEA-374: look-it-up routing phrasing/punctuation edge cases (HEA-365 follow-up)."""

from __future__ import annotations

import pytest

from hearth_nb.intent_router import TurnIntent, route_from_intent
from hearth_nb.turn_policy import (
    user_message_requests_web_research,
    web_lookup_override,
    web_lookup_vetoed,
)


def _intent(text: str) -> TurnIntent:
    return route_from_intent(text).turn_intent


# 1. Missing space after sentence punctuation.
def test_cancel_after_period_without_space():
    text = "Look it up on the web.don't look it up"
    assert web_lookup_override(text) is False
    assert web_lookup_vetoed(text) is True
    assert _intent(text) == TurnIntent.QUESTION_NO_TOOLS


def test_request_after_period_without_space():
    text = "Don't look it up.Look it up on the web"
    assert web_lookup_override(text) is True
    assert _intent(text) == TurnIntent.WEB_RESEARCH


def test_direct_lookup_after_period_without_space_is_web():
    assert user_message_requests_web_research("What is the Bears score?Look it up")
    assert user_message_requests_web_research("Bears game score.look it up")


# 2. Polite explicit-web phrasing.
@pytest.mark.parametrize(
    "text",
    [
        "I'd like you to look it up",
        "I would like you to look it up",
        "I want you to look it up",
        "I’d like you to look it up",
    ],
)
def test_polite_look_it_up_is_web(text):
    assert user_message_requests_web_research(text)
    assert _intent(text) == TurnIntent.WEB_RESEARCH


def test_polite_reaffirm_after_cancel():
    text = "Don't look it up. I'd like you to look it up"
    assert web_lookup_override(text) is True


def test_polite_search_the_web_phrasing_still_web():
    assert _intent("I'd like you to search the web for the bears score") == TurnIntent.WEB_RESEARCH


# 3. Incidental "online" substrings must not trigger web routing.
def test_research_online_is_not_a_web_cue():
    assert not user_message_requests_web_research("list my preferences about research online shopping")
    assert user_message_requests_web_research("search online for the bears score")


def test_preference_list_with_online_stays_preference_list():
    assert _intent("what preferences do you have online") == TurnIntent.PREFERENCE_LIST
    assert _intent("list my saved preferences while online") == TurnIntent.PREFERENCE_LIST


# Regression guards from the earlier (unmerged) attempt's review.
def test_private_source_still_blocks_polite_lookup():
    assert not user_message_requests_web_research("I'd like you to look it up in my notes")
    assert not user_message_requests_web_research("use your notes and look it up!")


def test_negated_polite_is_not_a_request():
    assert not user_message_requests_web_research("I don't want you to look it up")
    assert web_lookup_override("I'd like you to look it up. Don't look it up") is False


def test_non_request_suffix_still_not_lookup():
    assert not user_message_requests_web_research("I'd like you to look it up and down")


def test_hyphenated_word_before_cancel_unchanged():
    assert web_lookup_override("US-made cars: don't look it up") in (None, False)
    assert _intent("US-made cars: don't look it up") == TurnIntent.QUESTION_NO_TOOLS
