"""Loopback Ollama JSON-schema chat for research steps (HEA-98)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, TypeVar
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ValidationError

from hearth_nb.app import require_loopback_ollama_url
from hearth_nb.ollama_defaults import should_disable_thinking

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


def _has_declared_key(candidate: dict, model_cls: type[BaseModel]) -> bool:
    names = set(model_cls.model_fields)
    names.update(f.alias for f in model_cls.model_fields.values() if isinstance(f.alias, str))
    return bool(names & candidate.keys())


def _research_json_object(content: str, model_cls: type[T]) -> T:
    """Validate the usable JSON object after the last reasoning tag.

    HEA-283: if more than one distinct object validates, the reply is ambiguous and
    raises ValueError instead of silently returning the first one.
    """
    start = 0
    open_tags: list[str] = []
    for tag in re.finditer(r"<\s*(/?)\s*(think|redacted_thinking)\s*>", content, re.IGNORECASE):
        closing, name = tag.group(1), tag.group(2).lower()
        if closing:
            start = tag.end()
            if open_tags and open_tags[-1] == name:
                open_tags.pop()
        else:
            open_tags.append(name)
    if open_tags:
        raise ValueError("unclosed research reasoning tag")

    decoder = json.JSONDecoder()
    json_start = re.compile(r"[{\[]")
    found: T | None = None
    found_raw: Any = None
    while match := json_start.search(content, start):
        if match.group() == "[":
            if found is None:
                raise ValueError("expected a research JSON object, got an array")
            # Skip a whole trailing array so objects quoted inside it are not scanned.
            try:
                _, start = decoder.raw_decode(content, match.start())
            except json.JSONDecodeError:
                start = match.end()  # trailing bracketed text, e.g. "See [source]."
            continue
        try:
            candidate, start = decoder.raw_decode(content, match.start())
        except json.JSONDecodeError:
            start = match.end()
            continue
        if "$defs" in candidate or ("properties" in candidate and candidate.get("type") == "object"):
            continue
        try:
            parsed = model_cls.model_validate(candidate)
        except ValidationError:
            continue
        if found is not None and not _has_declared_key(candidate, model_cls):
            continue  # e.g. trailing {"status": "done"} validating as empty facts
        if found is not None and json.dumps(candidate, sort_keys=True) != json.dumps(
            found_raw, sort_keys=True
        ):
            raise ValueError("ambiguous research JSON objects")
        found, found_raw = parsed, candidate
    if found is None:
        raise ValueError("no valid research JSON object")
    return found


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
    temperature: float | None = None,
) -> T | None:
    """Use the configured Ollama context, keeping max_ctx for call compatibility. No temperature means the model's own."""
    require_loopback_ollama_url(settings.ollama_base_url)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    body = {
        "model": settings.ollama_model,
        "messages": messages,
        "stream": False,
        "format": schema,
        "options": {"num_ctx": settings.ollama_num_ctx},
    }
    if temperature is not None:
        body["options"]["temperature"] = temperature
    if should_disable_thinking(settings.ollama_model, getattr(settings, "ollama_reasoning_effort", None)):
        body["think"] = False
    url = f"{_ollama_native_base(settings)}/api/chat"
    owns = client is None
    timeout = max(0.1, float(timeout_seconds))
    if client is None:
        client = httpx.AsyncClient(timeout=timeout, trust_env=False)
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
        if isinstance(content, str):
            return _research_json_object(content, model_cls)
        return model_cls.model_validate(content)
    except Exception:
        logger.warning("research ollama JSON chat failed", exc_info=True)
        return None
    finally:
        if owns:
            await client.aclose()
