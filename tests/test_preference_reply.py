"""Preference routing helpers and false-save reply guard."""

from __future__ import annotations

from hearth_daemon.preference_reply import (
    finalize_preference_turn_reply,
    reply_claims_preference_saved,
    sanitize_preference_reply,
)
from hearth_daemon.turn_policy import (
    route_turn,
    user_message_preference_incomplete,
    user_message_requests_preference_save,
)


def test_remember_phrase_routes_no_web_when_incomplete() -> None:
    route = route_turn("Remember my preference: favorite_color is")
    assert route.tool_profile == "no_web"
    assert not route.omit_model_history


def test_factual_question_still_none() -> None:
    route = route_turn("What is the capital of France?")
    assert route.tool_profile == "none"


def test_preference_cues_detected() -> None:
    assert user_message_requests_preference_save("Don't forget my timezone is US/Pacific")
    assert user_message_requests_preference_save("I prefer short replies")


def test_incomplete_preference_detected() -> None:
    text = "Remember my preference: favorite_color is"
    assert user_message_preference_incomplete(text)


def test_false_save_claim_detected() -> None:
    assert reply_claims_preference_saved(
        "I'll remember that your favorite color is saved as a preference."
    )


def test_sanitize_incomplete_replaces_false_claim() -> None:
    out = sanitize_preference_reply(
        "Remember my preference: favorite_color is",
        "I'll remember that your favorite color is saved as a preference.",
        save_preference_succeeded=False,
        pattern_preference_saved=False,
    )
    assert reply_claims_preference_saved(out) is False
    assert "value" in out.lower()


def test_finalize_incomplete_always_asks() -> None:
    out = finalize_preference_turn_reply(
        "Remember my preference: favorite_color is",
        "My favorite color is red.",
        pattern_saved=None,
        tool_saved=None,
        save_preference_succeeded=False,
    )
    assert "value" in out.lower()
    assert "red" not in out


def test_finalize_pattern_save_is_deterministic() -> None:
    out = finalize_preference_turn_reply(
        "Remember that my favorite color is green",
        "hearth-e2e-ok3",
        pattern_saved=("favorite_color", "green"),
        tool_saved=None,
        save_preference_succeeded=False,
    )
    assert out == "Saved your preference: favorite color is green."