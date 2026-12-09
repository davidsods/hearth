"""Egress permit IPC auth helpers (handoff token; HEA-242)."""

from __future__ import annotations

from hearth_nb.egress_proxy_handoff import verify_handoff_token

__all__ = ["permit_ipc_handoff_authorized"]


def permit_ipc_handoff_authorized(token: str) -> bool:
    return verify_handoff_token(token)