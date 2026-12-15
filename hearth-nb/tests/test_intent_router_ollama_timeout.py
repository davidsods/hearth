"""Ollama intent router timeout settings and deterministic fallback."""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from types import SimpleNamespace

import httpx
import pytest

from hearth_nb.app import load_settings
from hearth_nb.intent_router import TurnIntent, resolve_turn_route, route_from_intent
from hearth_nb.intent_router_ollama import classify_turn_intent_ollama


@pytest.fixture
def router_settings() -> SimpleNamespace:
    return SimpleNamespace(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="Nanbeige4.3-3B",
        ollama_num_ctx=4096,
        intent_router_mode="ollama",
    )


def test_default_timeout_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.delenv("HEARTH_INTENT_ROUTER_TIMEOUT_SEC", raising=False)

    assert load_settings().intent_router_timeout_sec == 90.0


def test_timeout_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER_TIMEOUT_SEC", " 120.5 ")

    assert load_settings().intent_router_timeout_sec == 120.5


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_timeout_env_raises(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER_TIMEOUT_SEC", value)

    with pytest.raises(ValueError, match="HEARTH_INTENT_ROUTER_TIMEOUT_SEC must be > 0"):
        load_settings()


@pytest.mark.parametrize(
    ("overrides", "expected_timeout"),
    [
        ({"intent_router_timeout_sec": 45.5}, 45.5),
        ({}, 90.0),
        ({"intent_router_timeout_sec": 0}, 90.0),
        ({"intent_router_timeout_sec": "invalid"}, 90.0),
    ],
)
def test_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
    router_settings: SimpleNamespace,
    overrides: dict[str, float | str],
    expected_timeout: float,
) -> None:
    router_settings.__dict__.update(overrides)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"] == {
            "connect": 10.0,
            "read": expected_timeout,
            "write": 30.0,
            "pool": 30.0,
        }
        return httpx.Response(
            200,
            json={"message": {"content": '{"intent":"question_no_tools","confidence":0.9}'}},
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
    )

    result = asyncio.run(classify_turn_intent_ollama("What is 2+2?", router_settings))
    assert result is TurnIntent.QUESTION_NO_TOOLS


def _raise_read_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("simulated read timeout", request=request)


def test_read_timeout_returns_none_and_warns(
    router_settings: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    router_settings.intent_router_timeout_sec = 45.5

    async def classify() -> TurnIntent | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_raise_read_timeout)) as client:
            return await classify_turn_intent_ollama("What is 2+2?", router_settings, client=client)

    assert asyncio.run(classify()) is None
    records = [
        record for record in caplog.records if record.name == "hearth_nb.intent_router_ollama"
    ]
    (record,) = records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "Ollama intent router request timed out (ReadTimeout; configured read timeout 45.5 s)"
    )
    assert record.exc_info is None


def test_resolve_turn_route_falls_back_after_read_timeout(
    monkeypatch: pytest.MonkeyPatch, router_settings: SimpleNamespace
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _raise_read_timeout(request)

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
    )
    text = "Search the web for the weather tomorrow"

    assert asyncio.run(resolve_turn_route(text, router_settings)) == route_from_intent(text)
    assert len(requests) == 1
