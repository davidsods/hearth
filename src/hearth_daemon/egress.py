"""Dev/eval egress audit via sys.addaudithook (HEA-129; stdlib only)."""

from __future__ import annotations

import ipaddress
import json
import os
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

_ENV = "HEARTH_EGRESS_LOG"
_ALLOWED = frozenset({("127.0.0.1", 11434), ("::1", 11434)})

_log_path: Path | None = None
_lock = threading.Lock()
_hostname_lookups: set[tuple[str, int]] = set()
_hook_installed = False


def maybe_install_egress_logger() -> bool:
    """Enable audit logging when HEARTH_EGRESS_LOG is set. No-op when unset."""
    global _log_path, _hook_installed
    if _hook_installed:
        return _log_path is not None
    raw = os.environ.get(_ENV, "").strip()
    if not raw:
        _hook_installed = True
        return False
    _log_path = Path(raw).expanduser()
    _log_path.parent.mkdir(parents=True, exist_ok=True)
    sys.addaudithook(_audit_hook)
    _hook_installed = True
    return True


def _peer_host_port(address: Any) -> tuple[str, int] | None:
    if not isinstance(address, tuple) or len(address) < 2:
        return None
    host = address[0]
    port = address[1]
    if not isinstance(host, str) or not isinstance(port, int):
        return None
    return host, port


def _audit_hook(event: str, args: tuple[Any, ...]) -> None:
    if _log_path is None:
        return
    if event == "socket.getaddrinfo" and len(args) >= 2:
        host, port = args[0], args[1]
        if isinstance(host, str) and isinstance(port, int):
            with _lock:
                _hostname_lookups.add((host, port))
        return
    if event != "socket.connect" or len(args) < 2:
        return
    peer = _peer_host_port(args[1])
    if peer is None:
        return
    host, port = peer
    try:
        ipaddress.ip_address(host)
        resolved: str | None = host
    except ValueError:
        resolved = host if (host, port) in _hostname_lookups else None
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": host,
        "port": port,
        "resolved": resolved,
        "pid": os.getpid(),
    }
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with _lock:
        with _log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)


def summarize(log_path: Path | str) -> int:
    """Print destination counts; exit code 1 if any destination is outside local Ollama."""
    path = Path(log_path)
    counts: Counter[tuple[str, int]] = Counter()
    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                continue
            host = str(row.get("host", ""))
            port = int(row.get("port", 0))
            counts[(host, port)] += 1

    unexpected: list[tuple[str, int, int]] = []
    for (host, port), n in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        label = f"{host}:{port}"
        flag = "" if (host, port) in _ALLOWED else "  ** unexpected"
        print(f"{n:5d}  {label}{flag}")
        if (host, port) not in _ALLOWED:
            unexpected.append((host, port, n))

    if unexpected:
        print(
            "EGRESS_FAIL: destinations other than 127.0.0.1:11434 or ::1:11434",
            file=sys.stderr,
        )
        return 1
    if not counts:
        print("(no connections logged)")
    return 0


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "summarize":
        raise SystemExit(summarize(args[1]))
    print(f"usage: python -m hearth_daemon.egress summarize <log-path>", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    main()