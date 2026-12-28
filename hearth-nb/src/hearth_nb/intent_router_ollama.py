"""Optional Ollama JSON-schema intent classification (HEA-47)."""

from __future__ import annotations

import ast
import asyncio
import ipaddress
import json
import logging
import math
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urlparse

import httpx

from hearth_nb.flags import nb_semantic_preference_routing_enabled
from hearth_nb.intent_router import TurnIntent
from hearth_nb.intent_router_models import (
    IntentRouterOutput,
    intent_router_json_schema,
    turn_intent_from_router,
)
from hearth_nb.ollama_defaults import is_nanbeige_model, should_disable_thinking
from hearth_nb.reply_sanitize import strip_redacted_thinking

logger = logging.getLogger(__name__)

_ROUTER_PROMPT = (
    "Classify the user message into exactly one intent for a Mac personal assistant. "
    "Use web_research when the user wants live web lookup (e.g. check the web, "
    "search the web, on the web for something). "
    "Use stub_capability for calendar or email. Use reminder for remind/set/cancel/list. "
    # HEA-660: "plain facts unless web is explicit" kept questions about today off the web.
    "Also use web_research, even if the web isn't mentioned, when a right answer depends on today: "
    "weather, scores, news, prices, what is open, on, out or playing, opening hours, release dates, "
    "the newest version or model of something, or who holds a job or title now. "
    "Use question_no_tools for facts that don't change, chat, advice, writing, and text the user gives you. "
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
    "'Is the library open on Monday?' -> web_research. 'Who discovered gravity?' -> question_no_tools. "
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

    prompt = _ROUTER_PROMPT_CALENDAR_WRITE if nb_calendar_write_enabled() else _ROUTER_PROMPT
    if nb_semantic_preference_routing_enabled():
        prompt += (
            " Use preference_save when the user clearly asks Hearth to retain a specific fact or "
            "preference for future conversations. Consider the entire message: greetings, other "
            "questions, links, and trailing metadata do not cancel an explicit save request. A reminder "
            "date or reference to a calendar or email by itself is context, not a request to use "
            "those capabilities. Do not use preference_save for a reminder request alone, a quote, a request to recall a "
            "fact, an incidental statement, or a save request the user negates or withdraws. "
            "Use preference_incomplete if the user asks to save a preference without its value."
        )
    return prompt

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
# HEA-404: failed lookups are retried after a short cooldown so a router that ran
# while Ollama was still starting picks up the model's real stops once it recovers.
_MODEL_SHOW_FAILURE_TTL_SEC = 45.0
# Successful lookups are refreshed after ten minutes so a model recreated or pulled
# under the same tag while Hearth runs gets its new stops without a restart.
_MODEL_SHOW_SUCCESS_TTL_SEC = 600.0
_MODEL_SHOW_CACHE_MAX = 32


def _ollama_native_base(settings: Any) -> str:
    parsed = urlparse(settings.ollama_base_url)
    host = parsed.hostname or "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port or 11434
    return f"http://{host}:{port}"


def _model_show_host_is_loopback(native_base: str) -> bool:
    """Same loopback rule as Hearth's Ollama settings: localhost or any loopback IP."""
    host = (urlparse(native_base).hostname or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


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


_MODEL_SHOW_STOPS: OrderedDict[tuple[str, str], tuple[tuple[str, ...], float]] = OrderedDict()
_MODEL_SHOW_FAILURES: OrderedDict[tuple[str, str], float] = OrderedDict()


def _model_show_cache_clear() -> None:
    _MODEL_SHOW_STOPS.clear()
    _MODEL_SHOW_FAILURES.clear()


def _remember_model_show(cache: OrderedDict, key: tuple[str, str], value: object) -> None:
    cache[key] = value  # type: ignore[assignment]
    cache.move_to_end(key)
    while len(cache) > _MODEL_SHOW_CACHE_MAX:
        cache.popitem(last=False)


def _cached_model_stops(key: tuple[str, str]) -> tuple[str, ...] | None:
    """Cached stops, () while a recent failure is cooling down, or None to look up."""
    entry = _MODEL_SHOW_STOPS.get(key)
    if entry is not None:
        stops, stored_at = entry
        if time.monotonic() - stored_at < _MODEL_SHOW_SUCCESS_TTL_SEC:
            _MODEL_SHOW_STOPS.move_to_end(key)
            return stops
        del _MODEL_SHOW_STOPS[key]
    failed_at = _MODEL_SHOW_FAILURES.get(key)
    if failed_at is not None:
        if time.monotonic() - failed_at < _MODEL_SHOW_FAILURE_TTL_SEC:
            return ()
        del _MODEL_SHOW_FAILURES[key]
    return None


def _model_stops_from_show_payload(raw: bytes) -> tuple[str, ...] | None:
    """Model stops from an /api/show body; None when the body is malformed."""
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    return _parse_stop_lines(payload.get("parameters"), ("stop",)) or _parse_stop_lines(
        payload.get("modelfile"), ("PARAMETER", "stop")
    )


async def _fetch_model_stops(native_base: str, model: str) -> tuple[str, ...] | None:
    """POST /api/show within one overall deadline; None on any failure.

    A separate client is always used (no proxies, no redirects) so the chat client's
    lifecycle and transport are untouched.
    """
    deadline = time.monotonic() + _MODEL_SHOW_TIMEOUT_SEC
    show_client: httpx.AsyncClient | None = None
    try:
        async with asyncio.timeout(_MODEL_SHOW_TIMEOUT_SEC):
            show_client = httpx.AsyncClient(trust_env=False, follow_redirects=False)
            request = show_client.build_request(
                "POST",
                f"{native_base}/api/show",
                json={"model": model},
                timeout=httpx.Timeout(_MODEL_SHOW_TIMEOUT_SEC),
            )
            response = await show_client.send(request, stream=True, follow_redirects=False)
            try:
                if response.status_code != 200:
                    return None
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > _MODEL_SHOW_MAX_BYTES:
                        return None
            finally:
                await response.aclose()
    except Exception:
        return None
    finally:
        if show_client is not None:
            try:
                await show_client.aclose()
            except Exception:
                pass
    if time.monotonic() > deadline:
        return None
    return _model_stops_from_show_payload(bytes(body))


async def _resolve_model_stops(native_base: str, model: str) -> tuple[str, ...]:
    """Look up the model's own stops per (native base URL, model), with bounded caching."""
    key = (native_base, model)
    cached = _cached_model_stops(key)
    if cached is not None:
        return cached
    if not _model_show_host_is_loopback(native_base):
        _remember_model_show(_MODEL_SHOW_STOPS, key, ((), time.monotonic()))
        return ()
    stops = await _fetch_model_stops(native_base, model)
    if stops is None:
        _remember_model_show(_MODEL_SHOW_FAILURES, key, time.monotonic())
        return ()
    _MODEL_SHOW_FAILURES.pop(key, None)
    _remember_model_show(_MODEL_SHOW_STOPS, key, (stops, time.monotonic()))
    return stops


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
    options: dict[str, Any] = {"num_ctx": settings.ollama_num_ctx, "temperature": 0}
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
        if should_disable_thinking(settings.ollama_model, getattr(settings, "ollama_reasoning_effort", None)):
            body["think"] = False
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
            # One overall deadline covers connect and read; on expiry the request is
            # cancelled and its connection closed rather than left running.
            model_stops = await _resolve_model_stops(native_base, settings.ollama_model)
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
