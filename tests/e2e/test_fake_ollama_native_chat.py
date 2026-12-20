"""Fake Ollama native /api/chat for hybrid intent-router hermetic runs."""

from __future__ import annotations

import json

import httpx

from tests.e2e.fake_ollama import DEFAULT_INTENT_ROUTER_JSON, FakeOllamaServer


def test_fake_ollama_api_chat_returns_router_json() -> None:
    server = FakeOllamaServer(model_name="hermetic-model")
    server.start()
    try:
        resp = httpx.post(
            f"{server.native_url}/api/chat",
            json={"model": "hermetic-model", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert json.loads(data["message"]["content"]) == json.loads(DEFAULT_INTENT_ROUTER_JSON)
        assert len(server.state.native_chat_requests) == 1
    finally:
        server.stop()

def test_fake_ollama_replays_recorded_spreadsheet_only_for_sheet_schema() -> None:
    server = FakeOllamaServer()
    server.start()
    try:
        recorded = '<think>["</think>"]</think>{"title":"Final","sheets":[]}'
        with httpx.Client(base_url=server.native_url, timeout=5.0) as client:
            client.post("/hermetic/recorded-reply", json={"content": recorded}).raise_for_status()
            sheet = client.post("/api/chat", json={"format": {"properties": {"sheets": {}}}})
            assert sheet.json()["message"]["content"] == recorded
            router = client.post("/api/chat", json={"format": {"properties": {"intent": {}}}})
            assert json.loads(router.json()["message"]["content"]) == json.loads(DEFAULT_INTENT_ROUTER_JSON)
    finally:
        server.stop()
