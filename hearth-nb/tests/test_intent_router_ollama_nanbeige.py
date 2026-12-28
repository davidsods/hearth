"""Intent router /api/chat format fallback for Nanbeige (no Ollama JSON schema)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx

from hearth_nb.intent_router import TurnIntent
from hearth_nb.intent_router_ollama import classify_turn_intent_ollama
from hearth_nb.ollama_defaults import GPT_OSS_20B_MODEL, NANBEIGE_BASE_MODEL

_THINK_OPEN = "<" + "think" + ">"
_THINK_CLOSE = "</" + "think" + ">"


def _settings(*, model: str) -> SimpleNamespace:
    return SimpleNamespace(
        ollama_model=model,
        ollama_num_ctx=8192,
        ollama_base_url="http://127.0.0.1:11434/v1",
    )


def _mock_transport(
    handler,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_nanbeige_uses_prompt_json_path_and_strips_think_prefix() -> None:
    seen: list[dict] = []
    payload = {"intent": "web_research", "confidence": 0.92}
    content = (
        f"{_THINK_OPEN}\n\n{_THINK_CLOSE}\n\n"
        f"{json.dumps(payload)}"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": content}})

    client = _mock_transport(handler)

    async def _run() -> TurnIntent | None:
        try:
            return await classify_turn_intent_ollama(
                "search the web for cats",
                _settings(model=NANBEIGE_BASE_MODEL),
                client=client,
            )
        finally:
            await client.aclose()

    intent = asyncio.run(_run())

    assert len(seen) == 1
    body = seen[0]
    assert body["options"] == {"num_ctx": 8192, "temperature": 0, "num_predict": 128, "stop": ["}", "<|im_end|>", "<|im_start|>"]}
    assert "format" not in body
    assert body.get("think") is False
    assert "JSON schema" in body["messages"][0]["content"]
    assert intent == TurnIntent.WEB_RESEARCH


def test_format_400_retries_once_without_format() -> None:
    seen: list[dict] = []
    payload = {"intent": "question_no_tools", "confidence": 0.88}
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                400,
                text='{"error":"Failed to initialize samplers: std::exception"}',
            )
        return httpx.Response(
            200,
            json={"message": {"content": json.dumps(payload)}},
        )

    client = _mock_transport(handler)

    async def _run() -> TurnIntent | None:
        try:
            return await classify_turn_intent_ollama(
                "what is 2+2",
                _settings(model=GPT_OSS_20B_MODEL),
                client=client,
            )
        finally:
            await client.aclose()

    intent = asyncio.run(_run())

    assert len(seen) == 2
    for body in seen:
        assert body["options"] == {"num_ctx": 8192, "temperature": 0}
    assert "format" in seen[0]
    assert "think" not in seen[0]
    assert "format" not in seen[1]
    assert seen[1].get("think") is False
    assert intent == TurnIntent.QUESTION_NO_TOOLS


def test_gpt_oss_keeps_format_request_body() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": json.dumps(
                        {"intent": "web_research", "confidence": 0.9}
                    )
                }
            },
        )

    client = _mock_transport(handler)

    async def _run() -> None:
        try:
            await classify_turn_intent_ollama(
                "check the web for news",
                _settings(model=GPT_OSS_20B_MODEL),
                client=client,
            )
        finally:
            await client.aclose()

    asyncio.run(_run())

    assert len(seen) == 1
    assert seen[0]["options"] == {"num_ctx": 8192, "temperature": 0}
    assert "format" in seen[0]
    assert "think" not in seen[0]
