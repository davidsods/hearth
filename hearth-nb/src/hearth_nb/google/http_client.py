"""Read-only GET client for Google Gmail/Calendar APIs."""

from __future__ import annotations

from typing import Any

import httpx

from hearth_nb.egress_hosts import GOOGLE_API_EGRESS_HOSTS, host_from_https_url
from hearth_nb.egress_policy import user_egress_tool


class GoogleApiHttpError(RuntimeError):
    pass


class GoogleReadOnlyClient:
    """GET-only Google API access (token exchange lives in oauth_flow)."""

    def get_json(self, url: str, *, tool: str, headers: dict[str, str]) -> dict[str, Any]:
        host = host_from_https_url(url)
        if not host or host not in GOOGLE_API_EGRESS_HOSTS:
            raise GoogleApiHttpError(f"host_not_allowed:{host}")
        with user_egress_tool(tool, declared_hosts=GOOGLE_API_EGRESS_HOSTS):
            with httpx.Client(timeout=30.0) as client:
                response = client.get(url, headers=headers)
        if response.status_code == 401:
            raise GoogleApiHttpError("reconnect")
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise GoogleApiHttpError("bad_payload")
        return payload


def assert_get_only_method(method: str) -> None:
    if method.upper() != "GET":
        raise GoogleApiHttpError(f"method_not_allowed:{method}")