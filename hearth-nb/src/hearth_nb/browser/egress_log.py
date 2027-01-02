"""Browser audit and outbound request records through HEARTH_EGRESS_LOG."""

from __future__ import annotations

import os
from ipaddress import IPv6Address, ip_address

from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_logger import append_egress_record
from hearth_nb.egress_policy import current_tool_call_id
from hearth_nb.flags import is_flag_enabled


def log_browser_request_host(tool: str, host: str) -> None:
    if not os.environ.get("HEARTH_EGRESS_LOG", "").strip():
        return
    label = normalize_egress_host(host)
    if not label:
        return
    call_id = current_tool_call_id()
    record: dict[str, object] = {
        "kind": "browser_request",
        "tool": tool,
        "host": label,
        "engine": "nb",
    }
    if call_id:
        record["tool_call_id"] = call_id
    append_egress_record(record)


def log_browser_page_fetch(host: str) -> None:
    """Record the normalized host of an authorized top-level GET."""
    if not is_flag_enabled("HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED"):
        return
    if host == "localhost" or host.endswith(".localhost"):
        return
    try:
        address = ip_address(host)
    except ValueError:
        pass  # Ordinary DNS hostname.
    else:
        if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address.is_loopback:
            return
    append_egress_record({
        "kind": "tool",
        "phase": "request",
        "host": host,
        "reason": "fetch_web_page",
        "request_body_bytes": 0,
    })
