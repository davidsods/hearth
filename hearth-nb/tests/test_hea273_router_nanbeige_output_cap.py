"""HEA-273: Nanbeige router output cap tightened from 128 to 64 tokens."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from hearth_nb.intent_router import TurnIntent
from hearth_nb.intent_router_models import intent_router_json_schema
from hearth_nb.intent_router_ollama import (
    ROUTER_NUM_PREDICT,
    _chat_request_body,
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


def test_router_num_predict_is_64() -> None:
    assert ROUTER_NUM_PREDICT == 64


@pytest.mark.parametrize("use_format", [False, True])
def test_nanbeige_request_caps_output_at_64(use_format: bool) -> None:
    body = _chat_request_body(
        _settings(NANBEIGE_BASE_MODEL),
        "search the web for cats",
        intent_router_json_schema(),
        use_format=use_format,
    )
    assert body["options"]["num_predict"] == 64
    # No stop sequence: Ollama strips the stop string, which would drop the
    # closing brace, and a "}" stop would cut nested objects short.
    assert "stop" not in body["options"]
    assert "stop" not in body


def test_non_nanbeige_request_has_no_output_cap() -> None:
    body = _chat_request_body(
        _settings(GPT_OSS_20B_MODEL),
        "search the web for cats",
        intent_router_json_schema(),
        use_format=True,
    )
    assert "num_predict" not in body["options"]


def _classify(content: str) -> tuple[TurnIntent | None, list[dict]]:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": content}, "done_reason": "length"})

    async def _run() -> TurnIntent | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await classify_turn_intent_ollama(
                "organize my downloads folder", _settings(NANBEIGE_BASE_MODEL), client=client
            )

    return asyncio.run(_run()), seen


@pytest.mark.parametrize(
    "content",
    [
        # Compact object, then rambling cut by the cap.
        _THINK_STUB + '{"intent":"file_local","confidence":0.95}\n\n**Reasoning:** The user asks to "organize',
        # Pretty-printed fenced object (29 tokens observed), then rambling cut by the cap.
        _THINK_STUB
        + '```json\n{\n  "intent": "file_local",\n  "confidence": 0.95\n}\n```\n\n**Reasoning:** The user asks to',
    ],
)
def test_complete_json_before_cap_cut_rambling_still_parses(content: str) -> None:
    intent, seen = _classify(content)
    assert intent == TurnIntent.FILE_LOCAL
    assert seen[0]["options"]["num_predict"] == 64


def test_json_cut_before_closing_brace_fails_closed() -> None:
    # A reply truncated before the object closes is not guessed at; the router
    # returns None and the caller falls back to the rules.
    intent, _ = _classify(_THINK_STUB + '```json\n{\n  "intent": "file_local",\n  "confi')
    assert intent is None
