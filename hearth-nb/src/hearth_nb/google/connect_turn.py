"""Deterministic connect / disconnect turns."""

from __future__ import annotations

import os
import re

from hearth_nb.google.constants import SETUP_STEPS
from hearth_nb.google.flags import nb_google_connect_enabled
from hearth_nb.google.oauth_flow import connect_google_interactive, disconnect_google, is_google_connected

_CONNECT = re.compile(
    r"\b(?:connect|link|set\s*up)\s+(?:my\s+)?(?:gmail|google(?:\s+account)?|google\s+calendar)\b",
    re.I,
)
_DISCONNECT = re.compile(r"\bdisconnect\s+google\b", re.I)


def parse_google_connect_intent(text: str) -> str | None:
    stripped = (text or "").strip()
    if not stripped:
        return None
    if _DISCONNECT.search(stripped):
        return "disconnect"
    if _CONNECT.search(stripped):
        return "connect"
    return None


def handle_google_connect_turn(user_text: str) -> str | None:
    if not nb_google_connect_enabled():
        return None
    intent = parse_google_connect_intent(user_text)
    if intent is None:
        return None
    if intent == "disconnect":
        return disconnect_google()
    from hearth_nb.google.client_config import load_client_config

    if load_client_config() is None:
        return SETUP_STEPS
    if is_google_connected():
        return "Google is already connected (read-only). Say \"disconnect Google\" to remove access."
    callback = (os.environ.get("HEARTH_GOOGLE_EVAL_CONNECT_CALLBACK") or "").strip()
    if callback:
        verifier = (os.environ.get("HEARTH_GOOGLE_EVAL_CODE_VERIFIER") or "").strip()
        state = (os.environ.get("HEARTH_GOOGLE_EVAL_OAUTH_STATE") or "").strip()
        if verifier and state:
            from hearth_nb.google.oauth_flow import complete_connect_from_callback

            try:
                redirect_uri = (os.environ.get("HEARTH_GOOGLE_EVAL_CONNECT_REDIRECT_URI") or "").strip()
                if not redirect_uri:
                    from urllib.parse import urlparse

                    parsed = urlparse(callback)
                    redirect_uri = f"{parsed.scheme}://{parsed.netloc}{parsed.path or '/'}"
                token = complete_connect_from_callback(
                    callback,
                    verifier=verifier,
                    state=state,
                    redirect_uri=redirect_uri,
                )
                from hearth_nb.google.oauth_flow import save_token_after_validation

                save_token_after_validation(token)
                return "Google is connected (read-only Gmail and Calendar)."
            except RuntimeError as exc:
                if str(exc) == "scope_mismatch":
                    from hearth_nb.google.oauth_flow import connect_scope_mismatch_message

                    return connect_scope_mismatch_message()
                return f"Connect failed ({exc})."
    return connect_google_interactive(open_browser=False)