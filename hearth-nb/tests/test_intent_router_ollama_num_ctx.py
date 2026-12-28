"""Intent router must use the same Ollama num_ctx as the main turn (HEA-47)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from hearth_nb.app import build_config, load_settings, resolve_num_ctx
from hearth_nb.intent_router_ollama import classify_turn_intent_ollama
from hearth_nb.ollama_defaults import NANBEIGE_BASE_MODEL


def _main_turn_num_ctx(settings) -> int:
    extra = build_config(settings).providers.ollama.extra_body or {}
    return int(dict(extra.get("options") or {})["num_ctx"])


def _mock_chat_client(*, reply: dict) -> tuple[httpx.AsyncClient, list[dict]]:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": json.dumps(reply)}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def test_intent_router_num_ctx_matches_main_turn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", NANBEIGE_BASE_MODEL)
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
    monkeypatch.delenv("HEARTH_OLLAMA_NUM_CTX", raising=False)

    settings = load_settings()
    assert settings.ollama_num_ctx == resolve_num_ctx() == 32768

    client, bodies = _mock_chat_client(
        reply={"intent": "question_no_tools", "confidence": 0.9},
    )
    try:
        result = asyncio.run(
            classify_turn_intent_ollama("what is 2+2", settings, client=client)
        )
    finally:
        asyncio.run(client.aclose())

    assert result is not None
    main_num_ctx = _main_turn_num_ctx(settings)
    assert main_num_ctx == settings.ollama_num_ctx
    assert bodies[0]["options"] == {"num_ctx": main_num_ctx, "temperature": 0, "num_predict": 128, "stop": ["}", "<|im_end|>", "<|im_start|>"]}
