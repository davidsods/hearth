"""Ollama JSON schema intent router (HEA-47)."""

from __future__ import annotations

import json

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.intent_router import TurnIntent, resolve_turn_route
from hearth_daemon.intent_router_ollama import (
    classify_turn_intent_ollama,
    parse_intent_router_output,
)


def test_parse_intent_router_output_valid() -> None:
    raw = {"intent": "web_research", "confidence": 0.9}
    out = parse_intent_router_output(raw)
    assert out is not None
    assert out.intent.value == "web_research"


def test_parse_intent_router_output_rejects_malformed() -> None:
    assert parse_intent_router_output({"intent": "not_an_enum", "confidence": 1.0}) is None
    assert parse_intent_router_output("not json") is None


@pytest.mark.asyncio
async def test_classify_ollama_low_confidence_returns_none(monkeypatch) -> None:
    class FakeResp:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {
                "message": {
                    "content": json.dumps(
                        {"intent": "web_research", "confidence": 0.2}
                    )
                }
            }

    class FakeClient:
        async def post(self, *_a, **_k) -> FakeResp:
            return FakeResp()

        async def aclose(self) -> None:
            pass

    intent = await classify_turn_intent_ollama(
        "look up weather",
        Settings(),
        client=FakeClient(),  # type: ignore[arg-type]
    )
    assert intent is None


@pytest.mark.asyncio
async def test_resolve_turn_route_ambiguous_uses_deterministic_in_hybrid(monkeypatch) -> None:
    settings = Settings(HEARTH_INTENT_ROUTER="hybrid")

    async def _no_ollama(_t: str, _s: Settings, **_kw) -> TurnIntent | None:
        return None

    monkeypatch.setattr(
        "hearth_daemon.intent_router_ollama.classify_turn_intent_ollama",
        _no_ollama,
    )
    route = await resolve_turn_route(
        "Tell me something interesting about quantum physics maybe",
        settings,
    )
    assert route.tool_profile == "none"
    assert route.turn_intent == TurnIntent.QUESTION_NO_TOOLS