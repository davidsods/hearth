"""Load user-owned Desktop OAuth client metadata."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from hearth_nb.google.constants import _CLIENT_ACCOUNT
from hearth_nb.keychain import GOOGLE_CLIENT_SERVICE, get_secret, set_secret

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GoogleClientConfig:
    client_id: str
    client_secret: str | None
    redirect_uris: tuple[str, ...]


def _hearth_support_dir() -> Path:
    override = (os.environ.get("HEARTH_DATA_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library/Application Support/Hearth"


def default_client_json_path() -> Path:
    return _hearth_support_dir() / "google-oauth-client.json"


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


def load_client_config() -> GoogleClientConfig | None:
    keychain_raw = get_secret(GOOGLE_CLIENT_SERVICE, _CLIENT_ACCOUNT)
    if keychain_raw:
        parsed = _parse_client_json(keychain_raw)
        if parsed:
            return parsed
    path = default_client_json_path()
    if not path.is_file():
        return None
    try:
        parsed = _parse_client_json(path.read_text(encoding="utf-8"))
    except OSError:
        logger.debug("client json read failed", exc_info=True)
        return None
    if parsed is not None:
        try:
            set_secret(GOOGLE_CLIENT_SERVICE, _CLIENT_ACCOUNT, path.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("keychain client import skipped", exc_info=True)
    return parsed


def store_client_config_json(raw_json: str) -> GoogleClientConfig | None:
    parsed = _parse_client_json(raw_json)
    if parsed is None:
        return None
    set_secret(GOOGLE_CLIENT_SERVICE, _CLIENT_ACCOUNT, raw_json)
    return parsed