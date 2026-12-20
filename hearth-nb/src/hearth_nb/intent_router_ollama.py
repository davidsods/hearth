"""Optional Ollama JSON-schema intent classification (HEA-47)."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import math
from functools import lru_cache
from http.client import HTTPException
from typing import Any
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import httpx

from hearth_nb.http_egress import url_targets_loopback_only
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
    "Use stub_capability for calendar or email. Use reminder for remind/set/cancel/list. "
    "Use question_no_tools for plain facts unless web is explicit. "
    # HEA-375: private/internal lookup targets vs public web topics.
    "First decide where the answer lives. "
    "Private/internal target: the user wants you to look in their own files, notes, chat, "
    "email, calendar, employee handbook, internal wiki, company docs, or on their Mac. "
    "Then never answer web_research, even if they say 'look up' or 'not on the web'. "
    "Public topic: the user wants information from the public web, including topics that "
    "mention local devices, wikis, or the meaning of a quoted phrase. Then answer "
    "web_research if they ask to look up, search, or find it, or it needs current information. "
    "Examples: 'Look it up in the internal wiki.' -> question_no_tools. "
    "'Look up the score in our chat, not on the web' -> question_no_tools. "
    "'Look up what \'search our chat\' means' -> web_research. "
    "'Who wrote Hamlet? Look it up.' -> web_research. "
    "'Look up reviews of backup apps that run on my Mac' -> web_research. "
    "Multi-part messages: read every sentence and follow the user's final instruction. "
    "A later 'Don't search for X' that excludes only part of the topic still wants the web "
    "search: answer web_research. A later 'Don't look it up' or 'Don't search for' the same "
    "thing cancels the lookup: do not answer web_research. If the final instruction sends you "
    "to our chat, notes, files, or another private place, do not answer web_research. "
    "Examples: 'Search the web for used cars. Don't search for red cars.' -> web_research. "
    "'Look up used cars. Don't search for used cars.' -> question_no_tools. "
    "'Look it up on the web. Don't look it up.' -> question_no_tools. "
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
INTENT_ROUTER_TIMEOUT_SEC_DEFAULT = 90.0
ROUTER_NUM_PREDICT = 128
# HEA-273: Nanbeige sometimes rambles past the JSON until the cap. Stop at the
# first "}" so generation ends when the flat router object closes. Ollama drops
# the stop string, so the closing brace is restored before parsing, and only when
# the restored text decodes to a complete object (see _restore_stop_brace).
# A request "stop" list replaces the Ollama model's stops. Keep the model's
# stops alongside "}", with the known Nanbeige stops as a fallback.
_NANBEIGE_DEFAULT_STOPS = ("<|im_end|>", "<|im_start|>")
ROUTER_STOP_SEQUENCES = ["}", *_NANBEIGE_DEFAULT_STOPS]
_MODEL_SHOW_TIMEOUT_SEC = 2.0
_MODEL_SHOW_MAX_BYTES = 4 * 1024 * 1024


def _ollama_native_base(settings: Any) -> str:
    parsed = urlparse(settings.ollama_base_url)
    host = parsed.hostname or "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port or 11434
    return f"http://{host}:{port}"


class _NoModelShowRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _parse_stop_lines(text: object, prefix: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(text, str):
        return ()
    stops: dict[str, None] = {}
    for line in text.split("\n"):
        parts = line.split(maxsplit=len(prefix))
        if len(parts) != len(prefix) + 1 or tuple(parts[:-1]) != prefix:
            continue
        value = parts[-1].rstrip()
        if value.startswith('"'):
            try:
                value = json.loads(value)
            except ValueError:
                # Ollama's quoted values can also use Go escapes such as \x1b.
                try:
                    value = ast.literal_eval(value)
                except (SyntaxError, ValueError, RecursionError):
                    continue
        if isinstance(value, str) and value and value != "}":
            stops[value] = None
    return tuple(stops)


@lru_cache(maxsize=32)
def _lookup_model_stops(native_base: str, model: str) -> tuple[str, ...]:
    """Read Ollama's model stops, caching empty results when metadata is unavailable."""
    try:
        if not url_targets_loopback_only(native_base):
            return ()
        request = Request(
            f"{native_base}/api/show",
            data=json.dumps({"model": model}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = build_opener(ProxyHandler({}), _NoModelShowRedirect())
        with opener.open(request, timeout=_MODEL_SHOW_TIMEOUT_SEC) as response:
            if response.status != 200:
                return ()
            raw = response.read(_MODEL_SHOW_MAX_BYTES + 1)
        if len(raw) > _MODEL_SHOW_MAX_BYTES:
            return ()
        payload = json.loads(raw)
    except (OSError, ValueError, HTTPException, RecursionError):
        return ()
    if not isinstance(payload, dict):
        return ()
    return _parse_stop_lines(payload.get("parameters"), ("stop",)) or _parse_stop_lines(
        payload.get("modelfile"), ("PARAMETER", "stop")
    )


def _router_system_prompt(*, schema: dict[str, Any], use_format: bool) -> str:
    prompt = router_prompt()
    if use_format:
        return prompt
    return (
        f"{prompt}\n\n"
        "JSON schema (respond with JSON only, no markdown):\n"
        f"{json.dumps(schema, separators=(',', ':'))}"
    )


def _chat_request_body(
    settings: Any,
    user_text: str,
    schema: dict[str, Any],
    *,
    use_format: bool,
    brace_stop: bool = True,
    model_stops: tuple[str, ...] = (),
) -> dict[str, Any]:
    options: dict[str, Any] = {"num_ctx": settings.ollama_num_ctx}
    if is_nanbeige_model(settings.ollama_model):
        options["num_predict"] = ROUTER_NUM_PREDICT
        if brace_stop:
            options["stop"] = ["}", *(model_stops or _NANBEIGE_DEFAULT_STOPS)]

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
        "options": options,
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


def _has_remaining_think_markup(text: str) -> bool:
    lower = text.lower()
    return "<think" in lower or "redacted_thinking" in lower


def _router_text_after_think_strip(text: str) -> str | None:
    """Main reply sanitizer first; reject ambiguous leftover think tags for routing."""
    stripped = text.strip()
    if not stripped:
        return None
    bracket = _first_json_bracket_index(stripped)
    if bracket is not None and bracket[0] == "[":
        return None
    cleaned = strip_redacted_thinking(stripped)
    if _has_remaining_think_markup(cleaned):
        return None
    return cleaned


def _first_json_bracket_index(text: str) -> tuple[str, int] | None:
    for index, char in enumerate(text):
        if char in "{[":
            return char, index
    return None


def _validated_dict_from_router_text(text: str) -> dict[str, Any] | None:
    cleaned = _router_text_after_think_strip(text)
    if not cleaned:
        return None
    bracket = _first_json_bracket_index(cleaned)
    if bracket is None:
        return None
    kind, start = bracket
    if kind == "[":
        return None
    try:
        payload, _end = json.JSONDecoder().raw_decode(cleaned, start)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        IntentRouterOutput.model_validate(payload)
    except Exception:
        return None
    return payload


def _brace_depth_outside_strings(text: str) -> tuple[int, bool]:
    """Net "{" minus "}" outside JSON strings, and whether a string is still open."""
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
    return depth, in_string


def _restore_stop_brace(text: str) -> str | None:
    """Re-append the "}" that Ollama's stop sequence removed, when that is unambiguous.

    Returns the restored text only when the first JSON value starts with "{", the
    braces are unbalanced by exactly one (a nested or malformed reply that is off
    by more is left alone), no string is left open, and the restored text decodes
    as one complete JSON object. Otherwise None, so parsing stays fail-closed.
    """
    cleaned = _router_text_after_think_strip(text)
    if not cleaned:
        return None
    bracket = _first_json_bracket_index(cleaned)
    if bracket is None or bracket[0] != "{":
        return None
    tail = cleaned[bracket[1] :]
    depth, in_string = _brace_depth_outside_strings(tail)
    if depth != 1 or in_string:
        return None
    restored = tail.rstrip() + "}"
    try:
        payload, _end = json.JSONDecoder().raw_decode(restored)
    except json.JSONDecodeError:
        return None
    return restored if isinstance(payload, dict) else None


def _router_text_has_complete_json_object(text: str) -> bool:
    """True when the reply holds one complete JSON object, even if its schema is invalid.

    HEA-273: such a reply (for example an unknown intent label) was not cut by the
    "}" stop, so retrying without the stop would only repeat the same answer.
    """
    cleaned = _router_text_after_think_strip(text)
    if not cleaned:
        return False
    bracket = _first_json_bracket_index(cleaned)
    if bracket is None or bracket[0] != "{":
        return False
    try:
        payload, _end = json.JSONDecoder().raw_decode(cleaned, bracket[1])
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict)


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
    native_base = _ollama_native_base(settings)
    url = f"{native_base}/api/chat"
    use_prompt_json = is_nanbeige_model(settings.ollama_model)
    try:
        read_timeout = float(
            getattr(settings, "intent_router_timeout_sec", INTENT_ROUTER_TIMEOUT_SEC_DEFAULT)
        )
    except (TypeError, ValueError, OverflowError):
        read_timeout = INTENT_ROUTER_TIMEOUT_SEC_DEFAULT
    if not math.isfinite(read_timeout) or read_timeout <= 0:
        read_timeout = INTENT_ROUTER_TIMEOUT_SEC_DEFAULT
    owns_client = client is None
    if client is None:
        from hearth_nb.http_egress import httpx_client_extra_kwargs

        client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=read_timeout, write=30.0, pool=30.0),
            **httpx_client_extra_kwargs(loopback=True),
        )
    try:
        if use_prompt_json:
            try:
                # Bound the router's wait across both connection and response reads.
                model_stops = await asyncio.wait_for(
                    asyncio.to_thread(_lookup_model_stops, native_base, settings.ollama_model),
                    timeout=_MODEL_SHOW_TIMEOUT_SEC,
                )
            except Exception:
                model_stops = ()
            resp = await client.post(
                url,
                json=_chat_request_body(
                    settings, stripped, schema, use_format=False, model_stops=model_stops
                ),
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
        content = str((data.get("message") or {}).get("content", ""))
        parsed = parse_intent_router_output(content)
        if parsed is None and use_prompt_json:
            # A reply cut by num_predict is truncated, not stop-stripped; never repair it.
            stopped_by_length = data.get("done_reason") == "length"
            restored = None if stopped_by_length else _restore_stop_brace(content)
            if restored is not None:
                parsed = parse_intent_router_output(restored)
            elif not stopped_by_length and not _router_text_has_complete_json_object(content):
                # The "}" stop can also fire early (prose or a string before the
                # object closes). Retry once without it, as the router did before.
                resp = await client.post(
                    url,
                    json=_chat_request_body(
                        settings, stripped, schema, use_format=False, brace_stop=False
                    ),
                )
                resp.raise_for_status()
                content = str((resp.json().get("message") or {}).get("content", ""))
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
    except httpx.TimeoutException as exc:
        logger.warning(
            "Ollama intent router request timed out (%s; configured read timeout %g s)",
            type(exc).__name__,
            read_timeout,
        )
        return None
    except Exception:
        logger.exception("Ollama intent router request failed")
        return None
    finally:
        if owns_client:
            await client.aclose()
