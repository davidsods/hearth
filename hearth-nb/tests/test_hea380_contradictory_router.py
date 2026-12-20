"""HEA-380: contradictory web+private prompts and hybrid router-failure fallback."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hearth_nb.intent_router import TurnIntent, classify_turn_intent, resolve_turn_route

_CONTRADICTORY = [
    "Look it up on the web in the internal wiki",
    "Look it up on the internet in the employee handbook",
    "Look it up on the web, but check our chat first",
]
_PRIVATE = [
    "Look it up in the internal wiki.",
    "Look up the vacation policy in the employee handbook.",
    "Look it up in the internal wiki under Benefits",
    "Search our chat for the score.",
    "Look it up in my notes",
]
_PUBLIC = [
    "Look it up on the web.",
    "Look it up on the web for reviews of backup apps",
    "Look up reviews of backup apps that run on my Mac",
    "Look up what 'search our chat' means",
    "Search the web for the internal wiki software",
    "Search the web for help organizing my folders.",
    "What are the latest election results in our county?",
]


def _router(monkeypatch: pytest.MonkeyPatch, intent: TurnIntent | None) -> list[str]:
    calls: list[str] = []

    async def classify(user_text, settings):
        calls.append(user_text)
        return intent

    monkeypatch.setattr("hearth_nb.intent_router_ollama.classify_turn_intent_ollama", classify)
    return calls


def _route(text: str, mode: str = "hybrid") -> TurnIntent:
    route = asyncio.run(resolve_turn_route(text, SimpleNamespace(intent_router_mode=mode)))
    return route.turn_intent


@pytest.mark.parametrize("text", _CONTRADICTORY)
@pytest.mark.parametrize(
    ("model_intent", "expected"),
    [
        (TurnIntent.QUESTION_NO_TOOLS, TurnIntent.QUESTION_NO_TOOLS),
        (TurnIntent.WEB_RESEARCH, TurnIntent.WEB_RESEARCH),
    ],
)
def test_contradictory_web_private_prompt_is_left_to_model(
    text: str,
    model_intent: TurnIntent,
    expected: TurnIntent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert classify_turn_intent(text) == TurnIntent.WEB_RESEARCH
    calls = _router(monkeypatch, model_intent)

    assert _route(text) == expected
    assert calls == [text]


@pytest.mark.parametrize("text", _CONTRADICTORY + _PRIVATE)
@pytest.mark.parametrize("mode", ["hybrid", "ollama"])
def test_router_failure_fails_closed_for_private_targets(
    text: str, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Timeout, invalid JSON and low confidence all surface as None from the model router.
    _router(monkeypatch, None)

    assert _route(text, mode) == TurnIntent.QUESTION_NO_TOOLS


@pytest.mark.parametrize("text", _PUBLIC)
def test_router_failure_keeps_public_web_fallback(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _router(monkeypatch, None)

    assert _route(text) == TurnIntent.WEB_RESEARCH


def test_explicit_web_lookup_still_bypasses_hybrid_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _router(monkeypatch, TurnIntent.QUESTION_NO_TOOLS)

    assert _route("Look it up on the web.") == TurnIntent.WEB_RESEARCH
    assert calls == []


@pytest.mark.parametrize("text", _CONTRADICTORY + _PRIVATE)
def test_deterministic_mode_unchanged(text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _router(monkeypatch, None)

    assert _route(text, "deterministic") == classify_turn_intent(text)
    assert calls == []


# Codex round 1: "our wiki", "company docs" locations, and "in chat" as a public topic.
@pytest.mark.parametrize(
    "text",
    [
        "Look it up on the web in our wiki",
        "Look it up on the web in the company docs",
        "Look it up on the internet in the company documents",
    ],
)
def test_codex_private_locations_skip_bypass_and_fail_closed(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _router(monkeypatch, TurnIntent.QUESTION_NO_TOOLS)
    assert _route(text) == TurnIntent.QUESTION_NO_TOOLS
    assert calls == [text]

    _router(monkeypatch, None)
    assert _route(text) == TurnIntent.QUESTION_NO_TOOLS
    assert _route(text, "ollama") == TurnIntent.QUESTION_NO_TOOLS


@pytest.mark.parametrize(
    "text",
    [
        "Search the web for how to use emoji in chat",
        "Look it up on the web: etiquette in chat",
    ],
)
def test_codex_public_topic_mentioning_chat_keeps_web_fallback(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _router(monkeypatch, None)

    assert _route(text) == classify_turn_intent(text)


# Architecture Option A: bare "in wiki" is a public topic ("in wiki markup"), not a private source.
@pytest.mark.parametrize(
    "text",
    [
        "Look it up on the web for how to format tables in wiki markup",
        "Look it up on the web for how to edit pages in wiki software",
    ],
)
def test_bare_in_wiki_topic_keeps_explicit_web_bypass(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _router(monkeypatch, TurnIntent.QUESTION_NO_TOOLS)
    assert _route(text) == TurnIntent.WEB_RESEARCH
    assert calls == []

    _router(monkeypatch, None)
    assert _route(text) == TurnIntent.WEB_RESEARCH


@pytest.mark.parametrize(
    "text",
    [
        "Look it up on the web in the wiki",
        "Look it up on the web in our wiki",
        "Look it up on the web in my wiki",
        "Look it up on the web in the internal wiki",
    ],
)
def test_qualified_wiki_location_is_private(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _router(monkeypatch, TurnIntent.QUESTION_NO_TOOLS)
    assert _route(text) == TurnIntent.QUESTION_NO_TOOLS
    assert calls == [text]

    _router(monkeypatch, None)
    assert _route(text) == TurnIntent.QUESTION_NO_TOOLS
