"""HEA-144: the hybrid router model must not demote a public freshness question to no-tools."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hearth_nb.intent_router import TurnIntent, resolve_turn_route


def _route(text: str, model: TurnIntent | None) -> TurnIntent:
    async def classify(user_text, settings):
        return model

    import hearth_nb.intent_router_ollama as ollama

    original = ollama.classify_turn_intent_ollama
    ollama.classify_turn_intent_ollama = classify
    try:
        route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode="hybrid")))
    finally:
        ollama.classify_turn_intent_ollama = original
    return route.turn_intent


@pytest.mark.parametrize(
    "text",
    [
        "who won the most recent F1 race",
        "what's the latest macOS release",
        "what are the latest headlines",
        "who won the Bears game last night",
    ],
)
def test_public_freshness_question_stays_on_web_when_model_says_no_tools(text: str) -> None:
    assert _route(text, TurnIntent.QUESTION_NO_TOOLS) == TurnIntent.WEB_RESEARCH


@pytest.mark.parametrize(
    "text",
    [
        "what's the latest in my project notes",
        "who won the argument in my email thread",
        "find the latest news in our internal wiki",
        "don't search the web, who won the most recent F1 race",
    ],
)
def test_private_or_negated_freshness_still_follows_the_model(text: str) -> None:
    assert _route(text, TurnIntent.QUESTION_NO_TOOLS) != TurnIntent.WEB_RESEARCH


def test_model_agreeing_with_web_is_unchanged() -> None:
    assert _route("who won the most recent F1 race", TurnIntent.WEB_RESEARCH) == TurnIntent.WEB_RESEARCH
