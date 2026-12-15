"""Tolerant parsing of Nanbeige intent-router JSON (fences, trailing prose)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx

from hearth_nb.intent_router import TurnIntent
from hearth_nb.intent_router_models import turn_intent_from_router
from hearth_nb.intent_router_ollama import classify_turn_intent_ollama, parse_intent_router_output

_THINK_OPEN = "<" + "think" + ">"
_THINK_CLOSE = "</" + "think" + ">"
_REDACTED_OPEN = "<think>"
_REDACTED_CLOSE = "</think>"


def _turn_intent_from_router_text(raw: str) -> TurnIntent | None:
    parsed = parse_intent_router_output(raw)
    if parsed is None:
        return None
    return turn_intent_from_router(parsed)


def test_parse_fenced_json_after_think_prefix() -> None:
    raw = (
        f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\n"
        '```json\n{"intent":"web_research","confidence":0.95}\n```'
    )
    assert _turn_intent_from_router_text(raw) == TurnIntent.WEB_RESEARCH


def test_parse_json_with_trailing_reasoning_prose() -> None:
    raw = (
        f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\n"
        '{"intent":"web_research","confidence":0.9}\n\n**Reasoning:** blah'
    )
    assert _turn_intent_from_router_text(raw) == TurnIntent.WEB_RESEARCH


def test_parse_garbage_returns_none() -> None:
    assert parse_intent_router_output("not json at all") is None
    assert parse_intent_router_output('{"intent":"reminder","confidence":0.9}') is None


def test_parse_nested_unclosed_think_does_not_use_leaked_braces() -> None:
    raw = (
        f"{_REDACTED_OPEN}outer leak "
        f"{_REDACTED_OPEN}inner{_REDACTED_CLOSE} "
        '{"intent":"reminder","confidence":0.99} '
        f"{json.dumps({'intent': 'web_research', 'confidence': 0.91})}"
    )
    assert parse_intent_router_output(raw) is None


def test_parse_json_array_with_prose_returns_none() -> None:
    raw = '[{"intent":"web_research","confidence":0.9}] trailing text'
    assert parse_intent_router_output(raw) is None


def test_parse_fenced_json_array_with_trailing_prose_returns_none() -> None:
    raw = '```json\n[{"intent":"web_research","confidence":0.9}]\n```\nSome prose'
    assert parse_intent_router_output(raw) is None


def test_parse_prose_wrapped_json_array_with_object_returns_none() -> None:
    raw = (
        'Here is my answer:\n[{"intent":"web_research","confidence":0.95}]'
    )
    assert parse_intent_router_output(raw) is None


def test_parse_invalid_outer_object_does_not_use_nested_inner() -> None:
    raw = (
        '{"wrapper":"x","nested":{"intent":"web_research","confidence":0.99}}'
    )
    assert parse_intent_router_output(raw) is None


def test_parse_skips_decoy_brace_in_leading_prose() -> None:
    raw = (
        'Note: ignore {"intent":"reminder","confidence":0.99} '
        '{"intent":"web_research","confidence":0.88}'
    )
    assert _turn_intent_from_router_text(raw) == TurnIntent.WEB_RESEARCH


def test_classify_low_confidence_returns_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": json.dumps(
                        {"intent": "web_research", "confidence": 0.2}
                    )
                }
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    settings = SimpleNamespace(
        ollama_model="nanbeige/Nanbeige4.3-3B:q6_k",
        ollama_num_ctx=8192,
        ollama_base_url="http://127.0.0.1:11434/v1",
    )

    async def _run() -> TurnIntent | None:
        try:
            return await classify_turn_intent_ollama(
                "search the web",
                settings,
                client=client,
            )
        finally:
            await client.aclose()

    assert asyncio.run(_run()) is None