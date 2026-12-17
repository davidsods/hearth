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
from hearth_nb.flags import keychain_data_protection_enabled
from hearth_nb.keychain import get_secret
from hearth_nb.keychain.types import TAVILY_KEYCHAIN_ACCOUNT, TAVILY_KEYCHAIN_SERVICE
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.web_search_runtime import web_step_httpx_hooks, web_step_timeout

HEARTH_NB_TAVILY_ENABLED_ENV = "HEARTH_NB_TAVILY_ENABLED"
HEARTH_TAVILY_API_KEY_ENV = "HEARTH_TAVILY_API_KEY"
_TAVILY_SEARCH_URL = "https://api.tavily.com/search"
_DEFAULT_DAILY_CAP = 30
_COUNTER_NAME = "tavily_daily.json"
_COUNTER_LOCK = threading.Lock()


def tavily_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_TAVILY_ENABLED_ENV)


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
    """Read the API key; legacy mode allows the ``HEARTH_TAVILY_API_KEY`` override."""
    if keychain_data_protection_enabled():
        return (get_secret(TAVILY_KEYCHAIN_SERVICE, TAVILY_KEYCHAIN_ACCOUNT) or "").strip() or None
    env_key = (os.environ.get(HEARTH_TAVILY_API_KEY_ENV) or "").strip()
    if env_key:
        return env_key
    timeout = web_step_timeout(2)
    if timeout <= 0:
        return None
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", TAVILY_KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            check=False,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    key = result.stdout.strip()
    return key or None


def _scrub_secret_text(text: str) -> str:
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
    tracing.register_live_secret_redaction(cleaned)
    _install_key_log_filter()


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

        timeout = web_step_timeout(5.0)
        if timeout <= 0:
            return None, "research search step expired"
        data = {"query": query, "max_results": max_results}
        headers = {"Authorization": f"Bearer {key}"}
        proxy = httpx_request_extra_kwargs()
        if hooks := web_step_httpx_hooks(5.0):
            with httpx.Client(event_hooks=hooks, **proxy) as client:
                response = client.post(_TAVILY_SEARCH_URL, json=data, headers=headers)
        else:
            response = httpx.post(
                _TAVILY_SEARCH_URL, json=data, headers=headers, timeout=timeout, **proxy,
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
