"""Browser request logging (host only) through HEARTH_EGRESS_LOG (HEA-227)."""

from __future__ import annotations

import os

from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_logger import append_egress_record
from hearth_nb.egress_policy import current_tool_call_id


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