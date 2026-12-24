"""Opt-in dump of the Ollama chat body. Off unless HEARTH_NB_DUMP_PROVIDER_REQUEST is set."""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_DROP_KEYS = frozenset({"extra_headers", "api_key", "authorization", "token", "bot_token"})
_SUPPRESS_DUMP = ContextVar("hearth_nb_suppress_provider_request_dump", default=False)


@contextmanager
def suppress_provider_request_dump():
    token = _SUPPRESS_DUMP.set(True)
    try:
        yield
    finally:
        _SUPPRESS_DUMP.reset(token)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _DROP_KEYS:
                cleaned[str(key)] = "<redacted>"
            else:
                cleaned[str(key)] = _redact(item)
        return cleaned
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def maybe_dump_provider_request(payload: dict[str, Any]) -> None:
    """Append one JSON object per provider call. Never writes ~/.nanobot or API keys."""
    if _SUPPRESS_DUMP.get():
        return
    raw = (os.environ.get("HEARTH_NB_DUMP_PROVIDER_REQUEST") or "").strip()
    if not raw:
        return
    path = Path(raw).expanduser()
    try:
        resolved = path.resolve()
        banned = (Path.home() / ".nanobot").resolve()
        if resolved == banned or banned in resolved.parents:
            return
    except OSError:
        return
    body = _redact({key: value for key, value in payload.items() if key != "extra_headers"})
    line = json.dumps(body, default=str, ensure_ascii=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
