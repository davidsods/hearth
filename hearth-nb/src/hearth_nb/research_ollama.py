"""Loopback Ollama JSON-schema chat for research steps (HEA-98)."""

from __future__ import annotations

import json
import logging
import re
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


def _format_schema_request_failed(resp: httpx.Response) -> bool:
    """Nanbeige rejects JSON-schema formats with HTTP 400 'Failed to initialize samplers'."""
    if resp.status_code != 400:
        return False
    text = (resp.text or "").lower()
    return "sampler" in text or "failed to initialize" in text


def _research_json_object(content: str) -> dict:
    """Read the first JSON object after any leading reasoning and code fences."""
    content = re.sub(
        r"\A(?:\s*(?:<\s*(think|redacted_thinking)\s*>.*?</\s*\1\s*>|```(?:json)?))+",
        "",
        content,
        flags=re.IGNORECASE | re.DOTALL,
    )
    start = content.find("{")
    if start < 0 or content.lstrip().startswith("[") or re.search(
        r"<\s*/?\s*(?:think|redacted_thinking)\b", content[:start], re.IGNORECASE
    ):
        raise ValueError("expected a research JSON object")
    parsed, _ = json.JSONDecoder().raw_decode(content, start)
    return parsed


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
    """Use the configured Ollama context, keeping max_ctx for call compatibility."""
    require_loopback_ollama_url(settings.ollama_base_url)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    body = {
        "model": settings.ollama_model,
        "messages": messages,
        "stream": False,
        "format": schema,
        "options": {"num_ctx": settings.ollama_num_ctx},
    }
    url = f"{_ollama_native_base(settings)}/api/chat"
    owns = client is None
    timeout = max(0.1, float(timeout_seconds))
    if client is None:
        client = httpx.AsyncClient(timeout=timeout)
    try:
        resp = await client.post(url, json=body, timeout=timeout)
        if _format_schema_request_failed(resp):
            del body["format"]
            body["think"] = False
            messages[0]["content"] = (
                f"{system}\n\nJSON schema (respond with JSON only): {json.dumps(schema)}"
            )
            resp = await client.post(url, json=body, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        content = (data.get("message") or {}).get("content", "")
        parsed = _research_json_object(content) if isinstance(content, str) else content
        return model_cls.model_validate(parsed)
    except Exception:
        logger.warning("research ollama JSON chat failed", exc_info=True)
        return None
    finally:
        if owns:
            await client.aclose()
