"""Tolerant parsing of Nanbeige intent-router JSON (trailing prose, think prefixes)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx

from hearth_nb.intent_router import TurnIntent
from hearth_nb.intent_router_models import turn_intent_from_router
from hearth_nb.intent_router_ollama import classify_turn_intent_ollama, parse_intent_router_output
from hearth_nb.reply_sanitize import strip_redacted_thinking

_THINK_OPEN = "<" + "think" + ">"
_THINK_CLOSE = "</" + "think" + ">"
_REDACTED_OPEN = "<think>"
_REDACTED_CLOSE = "</think>"


def _turn_intent_from_router_text(raw: str) -> TurnIntent | None:
    parsed = parse_intent_router_output(raw)
    if parsed is None:
        return None
    return turn_intent_from_router(parsed)


def test_parse_plain_json() -> None:
    raw = '{"intent":"web_research","confidence":0.95}'
    assert _turn_intent_from_router_text(raw) == TurnIntent.WEB_RESEARCH


def test_parse_fenced_json() -> None:
    raw = '```json\n{"intent":"web_research","confidence":0.95}\n```'
    assert _turn_intent_from_router_text(raw) == TurnIntent.WEB_RESEARCH


def test_parse_json_with_leading_prose() -> None:
    raw = 'Answer:\n{"intent":"web_research","confidence":0.9}'
    assert _turn_intent_from_router_text(raw) == TurnIntent.WEB_RESEARCH


def test_parse_fenced_json_after_think_prefix() -> None:
    raw = (
        f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\n"
        '```json\n{"intent":"web_research","confidence":0.95}\n```'
    )
    assert _turn_intent_from_router_text(raw) == TurnIntent.WEB_RESEARCH


def test_parse_json_with_trailing_reasoning_prose() -> None:
    payload = '{"intent":"web_research","confidence":0.9}'
    ramble = (
        "The user explicitly asked for an online search, so this request needs a web lookup. "
    ) * 12
    raw = (
        f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\n"
        f"{payload}\n\nReasoning: {ramble}"
    )
    expected_intent = _turn_intent_from_router_text(payload)
    assert expected_intent == TurnIntent.WEB_RESEARCH
    assert _turn_intent_from_router_text(raw) == expected_intent


def test_parse_garbage_returns_none() -> None:
    assert parse_intent_router_output("not json at all") is None
    assert parse_intent_router_output('{"intent":"reminder","confidence":0.9}') is None


def test_parse_nested_unclosed_think_returns_none() -> None:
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
    raw = 'Here is my answer:\n[{"intent":"web_research","confidence":0.95}]'
    assert parse_intent_router_output(raw) is None


def test_parse_invalid_outer_object_does_not_use_nested_inner() -> None:
    raw = '{"wrapper":"x","nested":{"intent":"web_research","confidence":0.99}}'
    assert parse_intent_router_output(raw) is None


def test_parse_truncated_nested_object_returns_none() -> None:
    raw = '{"nested":{"intent":"web_research","confidence":0.99}'
    assert parse_intent_router_output(raw) is None


def test_parse_array_string_with_redacted_thinking_literal_returns_none() -> None:
    raw = (
        '["literal </think> with \\"escaped quote", '
        '{"intent":"web_research","confidence":0.9}]'
    )
    assert parse_intent_router_output(raw) is None


def test_parse_decoy_then_valid_object_uses_first_only() -> None:
    raw = (
        'Note: ignore {"intent":"reminder","confidence":0.99} '
        '{"intent":"web_research","confidence":0.88}'
    )
    assert parse_intent_router_output(raw) is None


def test_reply_sanitize_orphan_close_then_open_no_leak() -> None:
    raw = f"private reasoning{_REDACTED_CLOSE}{_REDACTED_OPEN}unfinished"
    out = strip_redacted_thinking(raw)
    assert "private reasoning" not in out
    assert _REDACTED_CLOSE not in out
    assert "unfinished" not in out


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
