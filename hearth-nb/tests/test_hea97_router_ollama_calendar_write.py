"""HEA-97: the hybrid router's Ollama fallback must not send calendar writes to the stub.

When the deterministic rules miss a create/move phrasing, the Ollama classifier
decides. With calendar writes enabled it is told about ``calendar_write`` and its
answer offers create_event; with them off the turn stays on the stub.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from hearth_nb.app import load_settings
from hearth_nb.intent_router import TurnIntent, build_turn_route, classify_turn_intent
from hearth_nb.intent_router_ollama import classify_turn_intent_ollama

# A phrasing the deterministic rules do not route to calendar_write.
_MISSED = "could you pencil me in with Dr. Patel sometime Thursday afternoon"


def _client(reply: dict) -> tuple[httpx.AsyncClient, list[dict]]:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": json.dumps(reply)}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def _classify(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, enabled: bool):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "true" if enabled else "false")
    settings = load_settings()
    client, bodies = _client({"intent": "calendar_write", "confidence": 0.9})
    try:
        intent = asyncio.run(classify_turn_intent_ollama(_MISSED, settings, client=client))
    finally:
        asyncio.run(client.aclose())
    body = bodies[0]
    prompt = body["messages"][0]["content"]
    schema = body.get("format")
    if schema is None:
        schema = json.loads(prompt.rsplit("\n", 1)[-1])
    return intent, prompt, schema


def test_rules_miss_this_phrasing() -> None:
    assert classify_turn_intent(_MISSED) == TurnIntent.QUESTION_NO_TOOLS


def test_ollama_calendar_write_offers_create_event_when_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    intent, prompt, schema = _classify(monkeypatch, tmp_path, enabled=True)
    assert "calendar_write" in prompt
    assert "stub_capability for calendar" not in prompt
    assert "calendar_write" in schema["$defs"]["RoutedIntentLabel"]["enum"]
    assert intent == TurnIntent.CALENDAR_WRITE
    route = build_turn_route(_MISSED, intent)
    assert "create_event" in (route.tool_allowlist or ())


def test_ollama_calendar_write_stays_on_stub_when_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    intent, prompt, _schema = _classify(monkeypatch, tmp_path, enabled=False)
    assert "Use stub_capability for calendar or email." in prompt
    assert intent == TurnIntent.STUB_CAPABILITY
    route = build_turn_route(_MISSED, intent)
    assert "create_event" not in (route.tool_allowlist or ())
