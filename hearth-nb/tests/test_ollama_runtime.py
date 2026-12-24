"""Ollama keep_alive merge and preload behavior in hearth-nb."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from hearth_nb.app import HearthSettings, warmup_ollama
from hearth_nb.ollama_client import OllamaUnavailableError
from hearth_nb.ollama_defaults import NANBEIGE_BASE_MODEL, QWEN4_BASE_MODEL
from hearth_nb.ollama_keep_alive import validate_keep_alive
from hearth_nb.ollama_runtime import merge_openai_model_settings, ollama_extra_body, preload_ollama_model


def _settings(**overrides: object) -> HearthSettings:
    defaults: dict[str, object] = {
        "ollama_base_url": "http://127.0.0.1:11434/v1",
        "ollama_model": "llama3.2",
        "ollama_num_ctx": 8192,
        "ollama_api_key": "ollama",
        "ollama_keep_alive": "30m",
        "ollama_preload_on_startup": True,
        "ollama_reasoning_effort": None,
        "data_dir": Path("data"),
    }
    defaults.update(overrides)
    return HearthSettings(**defaults)  # type: ignore[arg-type]


def test_validate_keep_alive_durations() -> None:
    assert validate_keep_alive("30m") == "30m"
    assert validate_keep_alive("1H") == "1h"
    assert validate_keep_alive("-1") == "-1"


def test_merge_model_settings_extra_body() -> None:
    settings = _settings(ollama_keep_alive="25m")
    merged = merge_openai_model_settings({"tool_choice": "none"}, settings=settings)
    assert merged is not None
    assert merged["extra_body"]["keep_alive"] == "25m"
    assert merged["tool_choice"] == "none"


def test_ollama_extra_body() -> None:
    settings = _settings()
    assert ollama_extra_body(settings) == {"keep_alive": "30m"}


def test_preload_skipped_when_disabled() -> None:
    settings = _settings(ollama_preload_on_startup=False)
    result = asyncio.run(warmup_ollama(settings))
    assert result.ok is True
    assert "disabled" in result.detail.lower()


@pytest.mark.parametrize(
    ("selected", "selected_running", "other", "think"),
    [
        (QWEN4_BASE_MODEL, QWEN4_BASE_MODEL, NANBEIGE_BASE_MODEL, False),
        ("registry.ollama.ai/library/Qwen4:35b-a3b", QWEN4_BASE_MODEL, NANBEIGE_BASE_MODEL, False),
        ("library/Qwen4", "qwen4:latest", QWEN4_BASE_MODEL, False),
        (NANBEIGE_BASE_MODEL, NANBEIGE_BASE_MODEL, QWEN4_BASE_MODEL, False),
        ("llama3.2", "llama3.2:latest", QWEN4_BASE_MODEL, None),
    ],
)
def test_startup_unloads_other_models_before_preloading(
    monkeypatch, selected, selected_running, other, think
) -> None:
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/ps":
            models = [{"name": selected_running}]
            if not calls:
                models.append({"name": other})
            calls.append("ps")
            return httpx.Response(200, json={"models": models})
        assert request.url.path == "/api/generate"
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"done": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr("hearth_nb.ollama_runtime.httpx.AsyncClient", lambda **_: client)
    assert asyncio.run(warmup_ollama(_settings(ollama_model=selected))).ok
    assert calls[0] == "ps"
    assert len(calls) == 4
    assert calls[1]["model"] == other and calls[1]["keep_alive"] == "0"
    assert calls[2] == "ps"
    assert calls[3]["model"] == selected and calls[3]["keep_alive"] == "30m"
    assert calls[3].get("think") is think


@pytest.mark.parametrize("runner_released", [True, False])
def test_startup_waits_for_unloaded_runner(monkeypatch, runner_released: bool) -> None:
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            calls.append("ps")
            models = [] if runner_released and calls.count("ps") == 3 else [{"name": NANBEIGE_BASE_MODEL}]
            return httpx.Response(200, json={"models": models})
        assert request.url.path == "/api/generate"
        calls.append(json.loads(request.content)["keep_alive"])
        return httpx.Response(200, json={"done": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr("hearth_nb.ollama_runtime.httpx.AsyncClient", lambda **_: client)
    result = asyncio.run(warmup_ollama(_settings(ollama_model=QWEN4_BASE_MODEL)))
    assert result.ok is runner_released
    if runner_released:
        assert calls == ["ps", "0", "ps", "ps", "30m"]
    else:
        assert calls == ["ps", "0", "ps", "ps", "ps"]
        assert "still loaded" in result.detail and NANBEIGE_BASE_MODEL in result.detail


def test_startup_reconcile_has_a_wall_clock_timeout(monkeypatch) -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/ps"
        await asyncio.Event().wait()
        pytest.fail("The mock request should have been cancelled")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr("hearth_nb.ollama_runtime.httpx.AsyncClient", lambda **_: client)
    monkeypatch.setattr("hearth_nb.ollama_runtime._RECONCILE_TIMEOUT_S", 0.01)
    with pytest.raises(OllamaUnavailableError, match="Timed out reconciling"):
        asyncio.run(preload_ollama_model(_settings(ollama_model=QWEN4_BASE_MODEL)))


def test_startup_skips_preload_if_unloading_fails(monkeypatch) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": NANBEIGE_BASE_MODEL}]})
        assert json.loads(request.content)["keep_alive"] == "0"
        return httpx.Response(500)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr("hearth_nb.ollama_runtime.httpx.AsyncClient", lambda **_: client)
    with pytest.raises(OllamaUnavailableError, match="Cannot reconcile"):
        asyncio.run(warmup_ollama(_settings(ollama_model=QWEN4_BASE_MODEL)))
