"""Loopback Ollama JSON-schema chat for research steps (HEA-98)."""

from __future__ import annotations

import json
import logging
from typing import Any, TypeVar
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel

from hearth_nb.app import require_loopback_ollama_url

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


def _ollama_native_base(settings: Any) -> str:
    require_loopback_ollama_url(settings.ollama_base_url)
    parsed = urlparse(settings.ollama_base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 11434
    return f"http://{host}:{port}"


async def ollama_json_chat(
    settings: Any,
    *,
    system: str,
    user: str,
    schema: dict,
    model_cls: type[T],
    client: httpx.AsyncClient | None = None,
    max_ctx: int = 4096,
    timeout_seconds: float = 60.0,
) -> T | None:
    require_loopback_ollama_url(settings.ollama_base_url)
    body = {
        "model": settings.ollama_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "format": schema,
        "options": {"num_ctx": min(settings.ollama_num_ctx, max_ctx)},
    }
    url = f"{_ollama_native_base(settings)}/api/chat"
    owns = client is None
    timeout = max(0.1, float(timeout_seconds))
    if client is None:
        client = httpx.AsyncClient(timeout=timeout)
    try:
        resp = await client.post(url, json=body, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        content = (data.get("message") or {}).get("content", "")
        parsed = json.loads(content) if isinstance(content, str) else content
        return model_cls.model_validate(parsed)
    except Exception:
        logger.warning("research ollama JSON chat failed", exc_info=True)
        return None
    finally:
        if owns:
            await client.aclose()