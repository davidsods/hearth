"""HEA-273: stop the Nanbeige router at the first "}" and restore the dropped brace."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from hearth_nb.intent_router import TurnIntent
from hearth_nb.intent_router_models import intent_router_json_schema
from hearth_nb.intent_router_ollama import (
    _chat_request_body,
    _restore_stop_brace,
    classify_turn_intent_ollama,
)
from hearth_nb.ollama_defaults import GPT_OSS_20B_MODEL, NANBEIGE_BASE_MODEL

_THINK_OPEN = "<" + "think" + ">"
_THINK_CLOSE = "</" + "think" + ">"
_THINK_STUB = f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\n"


def _settings(model: str) -> SimpleNamespace:
    return SimpleNamespace(
        ollama_model=model,
        ollama_num_ctx=32768,
        ollama_base_url="http://127.0.0.1:11434/v1",
    )


@pytest.mark.parametrize("use_format", [False, True])
def test_nanbeige_request_stops_at_closing_brace_and_keeps_128_backstop(use_format: bool) -> None:
    body = _chat_request_body(
        _settings(NANBEIGE_BASE_MODEL),
        "search the web for cats",
        intent_router_json_schema(),
        use_format=use_format,
    )
    assert body["options"]["stop"] == ["}"]
    # num_predict stays 128: a reply cut by a lower cap before its brace cannot be restored.
    assert body["options"]["num_predict"] == 128


def test_non_nanbeige_request_has_no_stop_sequence() -> None:
    body = _chat_request_body(
        _settings(GPT_OSS_20B_MODEL),
        "search the web for cats",
        intent_router_json_schema(),
        use_format=True,
    )
    assert "stop" not in body["options"]


def _classify(content: str, model: str = NANBEIGE_BASE_MODEL) -> TurnIntent | None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": content}, "done_reason": "stop"})

    async def _run() -> TurnIntent | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await classify_turn_intent_ollama(
                "organize my downloads folder", _settings(model), client=client
            )

    return asyncio.run(_run())


@pytest.mark.parametrize(
    "content",
    [
        # As returned by Ollama when the "}" stop fired (stop string stripped).
        _THINK_STUB + '{"intent":"file_local","confidence":0.95',
        _THINK_STUB + '{"intent": "file_local", "confidence": 0.95',
        _THINK_STUB + '```json\n{"intent":"file_local","confidence":0.95',
        _THINK_STUB + '```json\n{\n  "intent": "file_local",\n  "confidence": 0.95\n',
        # Extra field the parser already accepts; the brace still closes the flat object.
        _THINK_STUB + '{"intent":"file_local","confidence":0.95,"reason":"organize downloads"',
        # Brace inside a string value does not confuse the depth count.
        _THINK_STUB + '{"intent":"file_local","confidence":0.95,"reason":"a { brace"',
    ],
)
def test_stop_stripped_brace_is_restored(content: str) -> None:
    assert _classify(content) == TurnIntent.FILE_LOCAL


@pytest.mark.parametrize(
    "content",
    [
        # Complete replies (stop not hit, or stop string kept) parse as before.
        _THINK_STUB + '{"intent":"file_local","confidence":0.95}',
        _THINK_STUB + '```json\n{\n  "intent": "file_local",\n  "confidence": 0.95\n}\n```',
        _THINK_STUB + '{"intent":"file_local","confidence":0.95}\n\n**Reasoning:** blah',
    ],
)
def test_complete_replies_still_parse(content: str) -> None:
    assert _classify(content) == TurnIntent.FILE_LOCAL


@pytest.mark.parametrize(
    "content",
    [
        # Cut inside a string (a "}" in the string fired the stop): not restored.
        _THINK_STUB + '{"intent":"file_local","confidence":0.95,"reason":"ends with ',
        # Cut inside a number or key: restored text is not valid JSON.
        _THINK_STUB + '{"intent":"file_local","confidence":0.',
        _THINK_STUB + '{"intent":"file_lo',
        # Nested object: stopped at the inner "}", two braces missing; left alone.
        _THINK_STUB + '{"intent":"file_local","meta":{"a":1',
        # Arrays and non-JSON replies are never repaired.
        _THINK_STUB + '[{"intent":"file_local"',
        _THINK_STUB + "I cannot classify this",
        "",
        # Unknown label stays invalid after restoring.
        _THINK_STUB + '{"intent":"reminder","confidence":0.95',
        # Low confidence stays rejected after restoring.
        _THINK_STUB + '{"intent":"file_local","confidence":0.2',
    ],
)
def test_unrestorable_or_invalid_replies_fail_closed(content: str) -> None:
    assert _classify(content) is None


def test_restore_returns_none_for_balanced_text() -> None:
    assert _restore_stop_brace('{"intent":"file_local"}') is None


def test_non_nanbeige_fallback_path_does_not_restore() -> None:
    # gpt-oss uses the format path first; the stripped-brace restore is Nanbeige-only.
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(400, text='{"error":"Failed to initialize samplers"}')
        return httpx.Response(
            200, json={"message": {"content": '{"intent":"file_local","confidence":0.95'}}
        )

    async def _run() -> TurnIntent | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await classify_turn_intent_ollama(
                "organize my downloads folder", _settings(GPT_OSS_20B_MODEL), client=client
            )

    assert asyncio.run(_run()) is None
