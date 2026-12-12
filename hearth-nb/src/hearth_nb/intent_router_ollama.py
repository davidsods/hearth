"""Optional Ollama JSON-schema intent classification (HEA-47)."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from hearth_nb.intent_router import TurnIntent
from hearth_nb.intent_router_models import (
    IntentRouterOutput,
    intent_router_json_schema,
    turn_intent_from_router,
)

logger = logging.getLogger(__name__)

_ROUTER_PROMPT = (
    "Classify the user message into exactly one intent for a Mac personal assistant. "
    "Use web_research when the user wants live web lookup (e.g. check the web, "
    "search the web, on the web for something). "
    "Use stub_capability for calendar or email. Use reminder for remind/set/cancel/list. "
    "Use question_no_tools for plain facts unless web is explicit. "
    "Respond with JSON only."
)
# HEA-97: with calendar writes on, a create/move request the rules missed must not
# be sent to the stub, or create_event is never offered.
_ROUTER_PROMPT_CALENDAR_WRITE = _ROUTER_PROMPT.replace(
    "Use stub_capability for calendar or email.",
    "Use calendar_write when the user wants to add, schedule, book or move a calendar "
    "event or appointment. Use stub_capability for email.",
)


def router_prompt() -> str:
    from hearth_nb.calendar_write import nb_calendar_write_enabled

    return _ROUTER_PROMPT_CALENDAR_WRITE if nb_calendar_write_enabled() else _ROUTER_PROMPT

OLLAMA_MIN_CONFIDENCE = 0.55


def _ollama_native_base(settings: Any) -> str:
    parsed = urlparse(settings.ollama_base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 11434
    return f"http://{host}:{port}"


def parse_intent_router_output(raw: Any) -> IntentRouterOutput | None:
    """Validate router JSON; return None on malformed output."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    try:
        return IntentRouterOutput.model_validate(raw)
    except Exception:
        return None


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
    body = {
        "model": settings.ollama_model,
        "messages": [
            {"role": "system", "content": router_prompt()},
            {"role": "user", "content": stripped},
        ],
        "stream": False,
        "format": schema,
        "options": {"num_ctx": settings.ollama_num_ctx},
    }
    url = f"{_ollama_native_base(settings)}/api/chat"
    owns_client = client is None
    if client is None:
        from hearth_nb.http_egress import httpx_client_extra_kwargs

        client = httpx.AsyncClient(timeout=30.0, **httpx_client_extra_kwargs(loopback=True))
    try:
        resp = await client.post(url, json=body)
        resp.raise_for_status()
        data = resp.json()
        content = (data.get("message") or {}).get("content", "")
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