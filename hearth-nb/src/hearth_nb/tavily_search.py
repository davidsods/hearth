"""Optional Tavily web search slot (HEARTH_NB_TAVILY_ENABLED; plain httpx, no SDK).

Tavily's Python SDK is MIT but adds a dependency; this module uses stdlib + httpx
like the rest of hearth-nb web search.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import threading
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from hearth_nb import tracing
from hearth_nb.secret_redaction import redact_secrets

HEARTH_NB_TAVILY_ENABLED_ENV = "HEARTH_NB_TAVILY_ENABLED"
HEARTH_TAVILY_API_KEY_ENV = "HEARTH_TAVILY_API_KEY"
_TAVILY_KEYCHAIN_SERVICE = "hearth-tavily"
_TAVILY_SEARCH_URL = "https://api.tavily.com/search"
_DEFAULT_DAILY_CAP = 30
_COUNTER_NAME = "tavily_daily.json"
_REGISTERED_KEYS: set[str] = set()
_REGISTERED_LOCK = threading.Lock()
_COUNTER_LOCK = threading.Lock()


def tavily_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_TAVILY_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    val = str(raw).strip().lower()
    if val in {"0", "false", "no", "off"}:
        return False
    return val in {"1", "true", "yes", "on"}


def _nb_data_dir() -> Path:
    root = Path(os.environ.get("HEARTH_DATA_DIR", "data")).expanduser()
    nb = root / "nb"
    nb.mkdir(parents=True, exist_ok=True)
    return nb


def _daily_cap() -> int:
    raw = (os.environ.get("HEARTH_NB_TAVILY_DAILY_CAP") or "").strip()
    if raw.isdigit():
        return max(1, int(raw))
    return _DEFAULT_DAILY_CAP


def _counter_path() -> Path:
    return _nb_data_dir() / _COUNTER_NAME


def _read_counter() -> tuple[str, int]:
    path = _counter_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return date.today().isoformat(), 0
    if not isinstance(payload, dict):
        return date.today().isoformat(), 0
    day = str(payload.get("day") or "")
    count = int(payload.get("count") or 0)
    today = date.today().isoformat()
    if day != today:
        return today, 0
    return today, max(0, count)


def _write_counter(day: str, count: int) -> None:
    path = _counter_path()
    payload = json.dumps({"day": day, "count": count})
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()


def _daily_cap_exceeded() -> str | None:
    """Return a fallback reason when the soft daily cap is reached."""
    cap = _daily_cap()
    with _COUNTER_LOCK:
        day, count = _read_counter()
        if count >= cap:
            return f"tavily daily cap reached ({cap}/day)"
    return None


def _record_successful_tavily_call() -> None:
    """Count one Tavily call only after a successful non-empty response."""
    with _COUNTER_LOCK:
        day, count = _read_counter()
        _write_counter(day, count + 1)


def load_tavily_api_key() -> str | None:
    """``HEARTH_TAVILY_API_KEY`` overrides macOS keychain ``hearth-tavily`` (never logged)."""
    env_key = (os.environ.get(HEARTH_TAVILY_API_KEY_ENV) or "").strip()
    if env_key:
        return env_key
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", _TAVILY_KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            check=False,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    key = result.stdout.strip()
    return key or None


def _scrub_secret_text(text: str) -> str:
    with _REGISTERED_LOCK:
        secrets = tuple(_REGISTERED_KEYS)
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, "<REDACTED>")
    return redact_secrets(text)


class _TavilyKeyLogFilter(logging.Filter):
    """Drop the keychain value and tvly-shaped tokens from log records and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = _scrub_secret_text(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _scrub_secret_text(arg) if isinstance(arg, str) else arg for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    key: _scrub_secret_text(value) if isinstance(value, str) else value
                    for key, value in record.args.items()
                }
            if record.exc_info:
                record.exc_text = _scrub_secret_text(logging.Formatter().formatException(record.exc_info))
                record.exc_info = None
            elif isinstance(record.exc_text, str):
                record.exc_text = _scrub_secret_text(record.exc_text)
        except Exception:
            return True
        return True


def _install_key_log_filter() -> None:
    root = logging.getLogger()
    if not any(isinstance(item, _TavilyKeyLogFilter) for item in root.filters):
        root.addFilter(_TavilyKeyLogFilter())
    for handler in list(root.handlers):
        if not any(isinstance(item, _TavilyKeyLogFilter) for item in handler.filters):
            handler.addFilter(_TavilyKeyLogFilter())


def register_tavily_key_redaction(api_key: str) -> None:
    cleaned = str(api_key).strip()
    if len(cleaned) < 6:
        return
    with _REGISTERED_LOCK:
        fresh = cleaned not in _REGISTERED_KEYS
        if fresh:
            _REGISTERED_KEYS.add(cleaned)
    _install_key_log_filter()
    turn = tracing.current_turn()
    if turn is not None and turn.runtime is not None:
        turn.runtime.redactor.add_secret(cleaned)
    if not fresh:
        return
    with tracing._RUNTIMES_LOCK:
        for runtime in tracing._RUNTIMES.values():
            runtime.redactor.add_secret(cleaned)


def _result_urls(rows: object, max_results: int) -> list[str]:
    if not isinstance(rows, list):
        return []
    urls: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if href := str(row.get("href") or row.get("url") or "").strip():
            urls.append(href)
    return urls[:max_results]


def tavily_search_urls(query: str, *, max_results: int = 5) -> tuple[list[str] | None, str | None]:
    """Try Tavily when enabled. Returns (urls, None) on success or (None, fallback_reason)."""
    if not tavily_enabled():
        return None, None
    if cap_reason := _daily_cap_exceeded():
        tracing.trace_event("web_search.tavily.fallback", reason=_scrub_secret_text(cap_reason))
        return None, cap_reason
    key = load_tavily_api_key()
    if not key:
        reason = "tavily enabled but no API key configured"
        tracing.trace_event("web_search.tavily.fallback", reason=_scrub_secret_text(reason))
        return None, reason
    register_tavily_key_redaction(key)
    tracing.trace_event(
        "web_search.tavily.attempt",
        query=_scrub_secret_text(query),
        max_results=max_results,
    )
    try:
        from hearth_nb.http_egress import httpx_request_extra_kwargs

        response = httpx.post(
            _TAVILY_SEARCH_URL,
            json={"query": query, "max_results": max_results},
            headers={"Authorization": f"Bearer {key}"},
            timeout=5.0,
            **httpx_request_extra_kwargs(),
        )
        response.raise_for_status()
        payload: Any = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        # Type name only: exception text can echo request headers.
        reason = f"tavily error: {type(exc).__name__}"
        tracing.trace_event("web_search.tavily.fallback", reason=_scrub_secret_text(reason))
        return None, reason
    rows = payload.get("results") if isinstance(payload, dict) else None
    urls = _result_urls(rows, max_results)
    if urls:
        _record_successful_tavily_call()
        tracing.trace_event("web_search.tavily.ok", url_count=len(urls))
        return urls, None
    reason = "tavily returned no results"
    tracing.trace_event("web_search.tavily.fallback", reason=_scrub_secret_text(reason))
    return None, reason


def reset_tavily_daily_counter_for_tests() -> None:
    """Hermetic tests only."""
    with _COUNTER_LOCK:
        path = _counter_path()
        with contextlib.suppress(OSError):
            path.unlink()