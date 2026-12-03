"""Small Telegram Bot API helpers (token validation)."""

from __future__ import annotations

from typing import Any

import httpx

from hearth_daemon.secret_redaction import redact_secrets


def validate_bot_token(
    token: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 5.0,
) -> tuple[bool, str, str]:
    """Return (ok, user_visible_detail, bot_username). Never includes the token in messages."""
    cleaned = (token or "").strip()
    if not cleaned:
        return False, "Paste the bot token from BotFather.", ""
    url = f"https://api.telegram.org/bot{cleaned}/getMe"
    owns_client = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        response = http.get(url)
        payload: Any = response.json()
    except httpx.HTTPError as exc:
        return False, redact_secrets(f"Could not reach Telegram ({exc}). Try again."), ""
    except ValueError:
        return False, "Telegram returned an unexpected response. Try again.", ""
    finally:
        if owns_client:
            http.close()
    if not isinstance(payload, dict) or not payload.get("ok"):
        desc = payload.get("description") if isinstance(payload, dict) else "unknown"
        return (
            False,
            redact_secrets(f"Telegram rejected that token ({desc}). Check BotFather and retry."),
            "",
        )
    username = ""
    result = payload.get("result")
    if isinstance(result, dict):
        username = str(result.get("username") or "")
        first = str(result.get("first_name") or "").strip()
        if first and username:
            return True, f"Connected to {first} (@{username}).", username
        if username:
            return True, f"Connected to @{username}.", username
        if first:
            return True, f"Connected to {first}.", username
    return True, "Token verified.", username