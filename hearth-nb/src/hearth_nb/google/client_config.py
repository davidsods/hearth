"""User-owned Desktop OAuth client stored in keychain only (HEA-258)."""

from __future__ import annotations

import json
from dataclasses import dataclass

from hearth_nb.google.constants import _CLIENT_ACCOUNT
from hearth_nb.keychain import GOOGLE_CLIENT_SERVICE, get_secret, set_secret
from hearth_nb import tracing as trace_redaction


@dataclass(frozen=True)
class GoogleClientConfig:
    client_id: str
    client_secret: str | None
    redirect_uris: tuple[str, ...]


def _parse_client_json(raw: str) -> GoogleClientConfig | None:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    installed = data.get("installed") if isinstance(data, dict) else None
    web = data.get("web") if isinstance(data, dict) else None
    block = installed if isinstance(installed, dict) else web if isinstance(web, dict) else None
    if not isinstance(block, dict):
        return None
    client_id = str(block.get("client_id") or "").strip()
    if not client_id:
        return None
    secret = block.get("client_secret")
    client_secret = str(secret).strip() if secret else None
    uris_raw = block.get("redirect_uris") or []
    uris = tuple(str(u).strip() for u in uris_raw if str(u).strip()) if isinstance(uris_raw, list) else ()
    return GoogleClientConfig(client_id, client_secret, uris)


def _register_client_secret(config: GoogleClientConfig | None) -> GoogleClientConfig | None:
    if config is not None and config.client_secret:
        trace_redaction.register_live_secret_redaction(config.client_secret)
    return config


def load_client_config() -> GoogleClientConfig | None:
    keychain_raw = get_secret(GOOGLE_CLIENT_SERVICE, _CLIENT_ACCOUNT)
    if not keychain_raw:
        return None
    return _register_client_secret(_parse_client_json(keychain_raw))


def store_client_config_json(raw_json: str) -> GoogleClientConfig | None:
    parsed = _parse_client_json(raw_json)
    if parsed is None:
        return None
    set_secret(GOOGLE_CLIENT_SERVICE, _CLIENT_ACCOUNT, raw_json)
    return _register_client_secret(parsed)