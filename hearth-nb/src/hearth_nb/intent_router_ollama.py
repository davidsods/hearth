"""Optional Ollama JSON-schema intent classification (HEA-47)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from hearth_nb.intent_router import TurnIntent
from hearth_nb.intent_router_models import (
    IntentRouterOutput,
    intent_router_json_schema,
    turn_intent_from_router,
)
from hearth_nb.ollama_defaults import is_nanbeige_model
from hearth_nb.reply_sanitize import strip_redacted_thinking

logger = logging.getLogger(__name__)

_ROUTER_PROMPT = (
    "Classify the user message into exactly one intent for a Mac personal assistant. "
    "Use web_research when the user wants live web lookup (e.g. check the web, "
    "search the web, on the web for something). "
    "Use stub_capability for calendar or email. "
    "Use question_no_tools for plain facts unless web is explicit. "
    "Respond with JSON only."
)

OLLAMA_MIN_CONFIDENCE = 0.55


def _ollama_native_base(settings: Any) -> str:
    parsed = urlparse(settings.ollama_base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 11434
    return f"http://{host}:{port}"


def _router_system_prompt(*, schema: dict[str, Any], use_format: bool) -> str:
    if use_format:
        return _ROUTER_PROMPT
    return (
        f"{_ROUTER_PROMPT}\n\n"
        "JSON schema (respond with JSON only, no markdown):\n"
        f"{json.dumps(schema, separators=(',', ':'))}"
    )


def _chat_request_body(
    settings: Any,
    user_text: str,
    schema: dict[str, Any],
    *,
    use_format: bool,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": settings.ollama_model,
        "messages": [
            {
                "role": "system",
                "content": _router_system_prompt(schema=schema, use_format=use_format),
            },
            {"role": "user", "content": user_text},
        ],
        "stream": False,
        "options": {"num_ctx": settings.ollama_num_ctx},
    }
    if use_format:
        body["format"] = schema
    else:
        body["think"] = False
    return body


def _format_schema_request_failed(resp: httpx.Response) -> bool:
    if resp.status_code != 400:
        return False
    text = (resp.text or "").lower()
    return "sampler" in text or "failed to initialize" in text


_LEADING_CODE_FENCE = re.compile(
    r"^```(?:json)?\s*\r?\n?(.*?)\r?\n?```",
    re.DOTALL | re.IGNORECASE,
)


def _strip_code_fences(text: str) -> str:
    stripped = text.strip()
    match = _LEADING_CODE_FENCE.match(stripped)
    if match:
        return match.group(1).strip()
    return stripped


def _first_non_whitespace_char(text: str) -> str | None:
    for char in text:
        if not char.isspace():
            return char
    return None


def _top_level_object_start(text: str, *, from_index: int = 0) -> int | None:
    """Index of the first ``{`` that begins a top-level object (not inside ``[``])."""
    array_depth = 0
    in_string = False
    escape = False
    index = 0
    while index < len(text):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            index += 1
            continue
        if char == "[":
            array_depth += 1
        elif char == "]":
            array_depth = max(0, array_depth - 1)
        elif char == "{" and array_depth == 0 and index >= from_index:
            return index
        index += 1
    return None


def _validated_dict_from_router_text(text: str) -> dict[str, Any] | None:
    cleaned = _strip_code_fences(strip_redacted_thinking(text.strip()))
    if not cleaned:
        return None
    lead = _first_non_whitespace_char(cleaned)
    if lead == "[":
        return None
    decoder = json.JSONDecoder()

    def _accept(payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        try:
            IntentRouterOutput.model_validate(payload)
        except Exception:
            return None
        return payload

    search_from = 0
    while search_from < len(cleaned):
        start = _top_level_object_start(cleaned, from_index=search_from)
        if start is None:
            break
        try:
            payload, end = decoder.raw_decode(cleaned, start)
        except json.JSONDecodeError:
            search_from = start + 1
            continue
        accepted = _accept(payload)
        if accepted is not None:
            return accepted
        search_from = end
    return None


def parse_intent_router_output(raw: Any) -> IntentRouterOutput | None:
    """Validate router JSON; return None on malformed output."""
    if raw is None:
        return None
    if isinstance(raw, str):
        payload = _validated_dict_from_router_text(raw)
        if payload is None:
            return None
        raw = payload
    try:
        return IntentRouterOutput.model_validate(raw)
    except Exception:
        return None


def _content_from_chat_response(data: dict[str, Any]) -> str:
    content = (data.get("message") or {}).get("content", "")
    return strip_redacted_thinking(str(content))


async def classify_turn_intent_ollama(
    user_text: str,
    settings: Any,
    *,
    client: httpx.AsyncClient | None = None,
) -> TurnIntent | None:
    """Call Ollama with JSON schema; None when parse fails or confidence is low."""
    stripped = user_text.strip()
    if not stripped:
        return None
    schema = intent_router_json_schema()
    url = f"{_ollama_native_base(settings)}/api/chat"
    use_prompt_json = is_nanbeige_model(settings.ollama_model)
    owns_client = client is None
    if client is None:
        from hearth_nb.http_egress import httpx_client_extra_kwargs

        client = httpx.AsyncClient(timeout=30.0, **httpx_client_extra_kwargs(loopback=True))
    try:
        if use_prompt_json:
            resp = await client.post(
                url,
                json=_chat_request_body(settings, stripped, schema, use_format=False),
            )
        else:
            resp = await client.post(
                url,
                json=_chat_request_body(settings, stripped, schema, use_format=True),
            )
            if _format_schema_request_failed(resp):
                resp = await client.post(
                    url,
                    json=_chat_request_body(settings, stripped, schema, use_format=False),
                )
        resp.raise_for_status()
        data = resp.json()
        content = _content_from_chat_response(data)
        parsed = parse_intent_router_output(content)
        if parsed is None:
            logger.warning("Ollama intent router returned invalid JSON")
            return None
        if parsed.confidence < OLLAMA_MIN_CONFIDENCE:
            logger.info(
                "Ollama intent router low confidence %.2f for %r",
                parsed.confidence,
                stripped[:80],
            )
            return None
        return turn_intent_from_router(parsed)
    except Exception:
        logger.exception("Ollama intent router request failed")
        return None
    finally:
        if owns_client:
            await client.aclose()