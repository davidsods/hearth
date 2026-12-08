"""HTTP client egress proxy settings for OS sandbox mode (HEA-242; stdlib only)."""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlparse

_PROXY_PORT_ENV = "HEARTH_NB_EGRESS_PROXY_PORT"


def egress_http_proxy_port() -> int | None:
    raw = os.environ.get(_PROXY_PORT_ENV, "").strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def egress_http_proxy_url() -> str | None:
    port = egress_http_proxy_port()
    if port is None:
        return None
    return f"http://127.0.0.1:{port}"


def httpx_request_extra_kwargs() -> dict[str, Any]:
    """Extra kwargs for module-level ``httpx.get`` / ``httpx.post`` (proxy only)."""
    proxy = egress_http_proxy_url()
    if proxy is None:
        return {}
    return {"proxy": proxy}


def httpx_client_extra_kwargs(*, loopback: bool = False) -> dict[str, Any]:
    """Extra kwargs for ``httpx.Client`` / ``AsyncClient`` constructors."""
    if loopback:
        return {"trust_env": False}
    proxy = egress_http_proxy_url()
    if proxy is None:
        return {"trust_env": False}
    return {"trust_env": False, "proxy": proxy}


def url_targets_loopback_only(url: str) -> bool:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return True
    if host in {"127.0.0.1", "localhost", "::1", "[::1]"}:
        return True
    return host.endswith(".localhost")