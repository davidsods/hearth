"""HEA-394: URL prefetch vs private sources (chat phrase, "don't need to look it up", hybrid model)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hearth_nb.intent_router import TurnIntent, resolve_turn_route
from hearth_nb.turn_policy import url_prefetch_vetoed, web_lookup_override

URL = "https://example.com/a"


@pytest.mark.parametrize(
    "text",
    [
        "Look up the score in our chat, not on the web: https://example.com/chat.",
        "Search through this conversation instead of the web: https://example.com/c",
        "You don't need to look it up: https://example.com/a",
        "You do not have to look it up: https://example.com/a",
    ],
)
def test_prefetch_vetoed(text):
    assert url_prefetch_vetoed(text)


@pytest.mark.parametrize(
    "text",
    [
        f"Look up the score on the web, not in our chat: {URL}",
        f"Summarize {URL}",
        f"You don't need to worry about the layout, just summarize {URL}",
        f"Look it up on the web: {URL}",
        f"Check our chat, then look up {URL}",
    ],
)
def test_prefetch_not_vetoed(text):
    assert not url_prefetch_vetoed(text)


def test_dont_need_to_look_it_up_cancels_lookup():
    assert web_lookup_override("You don't need to look it up.") is False
    assert web_lookup_override("You don't need to look it up, but search the web for bears") is True


def _route(text: str, model, mode: str = "hybrid") -> tuple[TurnIntent, list[str]]:
    calls: list[str] = []

    async def classify(user_text, settings):
        calls.append(user_text)
        if isinstance(model, Exception):
            raise model
        return model

    import hearth_nb.intent_router_ollama as ollama

    original = ollama.classify_turn_intent_ollama
    ollama.classify_turn_intent_ollama = classify
    try:
        route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))
    finally:
        ollama.classify_turn_intent_ollama = original
    return route.turn_intent, calls


_PRIVATE_URL = [
    "Summarize the employee handbook https://example.com/handbook",
    "Check our internal wiki: https://example.com/wiki",
    "> Vacation policy applies to all staff.\nIs this right? https://example.com/hr",
]


@pytest.mark.parametrize("text", _PRIVATE_URL)
def test_model_private_verdict_blocks_url_web_route(text):
    intent, calls = _route(text, TurnIntent.QUESTION_NO_TOOLS)
    assert intent == TurnIntent.QUESTION_NO_TOOLS
    assert calls == [text]


@pytest.mark.parametrize("text", _PRIVATE_URL)
@pytest.mark.parametrize("model", [TurnIntent.WEB_RESEARCH, None, RuntimeError("down")])
def test_model_web_or_failure_keeps_url_web_route(text, model):
    intent, _ = _route(text, model)
    assert intent == TurnIntent.WEB_RESEARCH


def test_plain_url_never_asks_the_model():
    intent, calls = _route(f"Summarize {URL}", TurnIntent.QUESTION_NO_TOOLS)
    assert intent == TurnIntent.WEB_RESEARCH
    assert calls == []


def test_deterministic_mode_never_asks_the_model():
    intent, calls = _route(_PRIVATE_URL[0], TurnIntent.QUESTION_NO_TOOLS, mode="deterministic")
    assert intent == TurnIntent.WEB_RESEARCH
    assert calls == []
