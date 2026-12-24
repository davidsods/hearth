"""Ollama keep-alive, preload, and request extras (HEA-74)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from hearth_nb.ollama_client import OllamaUnavailableError, _ollama_root
from hearth_nb.ollama_defaults import canonical_ollama_model_tag, should_disable_thinking
from hearth_nb.ollama_keep_alive import validate_keep_alive

logger = logging.getLogger(__name__)

_RECONCILE_TIMEOUT_S = 5.0
_UNLOAD_CHECKS = 3
_UNLOAD_RETRY_DELAY_S = 0.2


class OllamaRuntimeSettings(Protocol):
    ollama_preload_on_startup: bool
    ollama_base_url: str
    ollama_keep_alive: str
    ollama_model: str


def ollama_extra_body(settings: OllamaRuntimeSettings) -> dict[str, Any]:
    """OpenAI-compatible `extra_body` fields for Ollama chat requests."""
    ka = validate_keep_alive(settings.ollama_keep_alive)
    return {"keep_alive": ka}


def merge_openai_model_settings(
    base: dict[str, Any] | None,
    *,
    settings: OllamaRuntimeSettings,
) -> dict[str, Any] | None:
    """Merge Hearth Ollama extras into pydantic-ai model_settings."""
    extras = ollama_extra_body(settings)
    if base is None and not extras:
        return None
    merged: dict[str, Any] = dict(base or {})
    body = dict(merged.get("extra_body") or {})
    body.update(extras)
    merged["extra_body"] = body
    return merged


@dataclass(frozen=True)
class PreloadResult:
    ok: bool
    detail: str


async def _request_ollama_unload(client: httpx.AsyncClient, url: str, model: str) -> None:
    response = await client.post(
        url, json={"model": model, "prompt": "", "stream": False, "keep_alive": "0"}
    )
    response.raise_for_status()


async def _other_running_models(client: httpx.AsyncClient, root: str, selected_tag: str) -> list[str]:
    running = await client.get(f"{root}/api/ps")
    running.raise_for_status()
    models = running.json()["models"]
    if not isinstance(models, list):
        raise ValueError("Ollama /api/ps did not return a model list")
    others = []
    for entry in models:
        model = entry["name"]
        if not isinstance(model, str) or not model.strip():
            raise ValueError("Ollama /api/ps returned an invalid model name")
        if canonical_ollama_model_tag(model) != selected_tag:
            others.append(model)
    return others


async def preload_ollama_model(
    settings: OllamaRuntimeSettings,
    *,
    timeout: float = 120.0,
) -> PreloadResult:
    """
    Unload other models, then warm the configured model into Ollama RAM.

    Uses the native ``/api/generate`` endpoint with an empty prompt so the model stays
    loaded according to ``HEARTH_OLLAMA_KEEP_ALIVE``.
    """
    if not settings.ollama_preload_on_startup:
        return PreloadResult(ok=True, detail="Preload disabled (HEARTH_OLLAMA_PRELOAD_ON_STARTUP=false).")

    root = _ollama_root(settings.ollama_base_url)
    keep_alive = validate_keep_alive(settings.ollama_keep_alive)
    url = f"{root}/api/generate"
    payload = {
        "model": settings.ollama_model,
        "prompt": "",
        "stream": False,
        "keep_alive": keep_alive,
    }
    if should_disable_thinking(settings.ollama_model, getattr(settings, "ollama_reasoning_effort", None)):
        payload["think"] = False
    logger.info(
        "Preloading Ollama model=%s keep_alive=%s",
        settings.ollama_model,
        keep_alive,
    )
    try:
        from hearth_nb.http_egress import httpx_client_extra_kwargs

        async with httpx.AsyncClient(timeout=timeout, **httpx_client_extra_kwargs(loopback=True)) as client:
            selected_tag = canonical_ollama_model_tag(settings.ollama_model)
            async with asyncio.timeout(_RECONCILE_TIMEOUT_S):
                others = await _other_running_models(client, root, selected_tag)
                for model in others:
                    await _request_ollama_unload(client, url, model)
                for check in range(_UNLOAD_CHECKS):
                    if not others:
                        break
                    if check:
                        await asyncio.sleep(_UNLOAD_RETRY_DELAY_S)
                    others = await _other_running_models(client, root, selected_tag)
            if others:
                return PreloadResult(
                    ok=False,
                    detail=f"Ollama preload skipped for {settings.ollama_model}: "
                    f"other models still loaded after unload: {', '.join(others)}.",
                )
            response = await client.post(url, json=payload)
            if response.status_code >= 400:
                detail = response.text.strip() or f"HTTP {response.status_code}"
                return PreloadResult(
                    ok=False,
                    detail=f"Ollama preload failed for {settings.ollama_model}: {detail}",
                )
    except TimeoutError as exc:
        raise OllamaUnavailableError(f"Timed out reconciling loaded Ollama models at {root}.") from exc
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise OllamaUnavailableError(
            f"Cannot reconcile loaded Ollama models or preload at {root}. Detail: {exc}"
        ) from exc
    return PreloadResult(
        ok=True,
        detail=f"Model {settings.ollama_model!r} preloaded (keep_alive={keep_alive}).",
    )


async def unload_ollama_model(settings: OllamaRuntimeSettings, *, timeout: float = 30.0) -> None:
    """Request Ollama to unload the configured model from RAM (benchmark cold starts)."""
    root = _ollama_root(settings.ollama_base_url)
    url = f"{root}/api/generate"
    try:
        from hearth_nb.http_egress import httpx_client_extra_kwargs

        async with httpx.AsyncClient(timeout=timeout, **httpx_client_extra_kwargs(loopback=True)) as client:
            await _request_ollama_unload(client, url, settings.ollama_model)
    except httpx.HTTPError as exc:
        logger.warning("Ollama unload request failed (ignored): %s", exc)
