"""Dynamic egress host permits for the localhost CONNECT proxy (HEA-242; stdlib only).

The OS sandboxed daemon publishes active tool/channel declared hosts here so an
unsandboxed proxy sibling can apply the same allowlist as ``egress_enforce``.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from hearth_nb.egress_hosts import normalize_egress_host

_PERMITS_BASENAME = "egress-proxy-permits.json"


def egress_proxy_permits_path() -> Path:
    data = os.environ.get("HEARTH_DATA_DIR", "").strip()
    root = Path(data).expanduser() if data else Path(os.environ.get("TMPDIR", "/tmp"))
    return root / _PERMITS_BASENAME


def read_proxy_permit_hosts() -> frozenset[str]:
    path = egress_proxy_permits_path()
    if not path.is_file():
        return frozenset()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return frozenset()
    if not isinstance(payload, dict):
        return frozenset()
    raw = payload.get("hosts")
    if not isinstance(raw, list):
        return frozenset()
    hosts = {normalize_egress_host(str(item)) for item in raw if str(item).strip()}
    return frozenset(h for h in hosts if h)


def write_proxy_permit_hosts(hosts: frozenset[str]) -> None:
    path = egress_proxy_permits_path()
    normalized = sorted(h for h in {normalize_egress_host(x) for x in hosts} if h)
    body = json.dumps({"hosts": normalized}, indent=0) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".egress-proxy-permits-", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        tmp_path.replace(path)
    finally:
        if tmp_path.is_file():
            tmp_path.unlink(missing_ok=True)


def clear_proxy_permit_hosts() -> None:
    write_proxy_permit_hosts(frozenset())