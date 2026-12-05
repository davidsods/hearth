"""Dev/eval egress audit via sys.addaudithook plus optional process sampler (HEA-129/161)."""

from __future__ import annotations

import atexit
import ipaddress
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

_ENV = "HEARTH_EGRESS_LOG"
_SAMPLER_INTERVAL_ENV = "HEARTH_EGRESS_SAMPLER_INTERVAL"
_ALLOWED = frozenset({("127.0.0.1", 11434), ("::1", 11434)})

_log_path: Path | None = None
_lock = threading.Lock()
_hostname_lookups: set[tuple[str, int]] = set()
_hook_installed = False

_sampler_thread: threading.Thread | None = None
_sampler_stop: threading.Event | None = None
_sampler_enabled = False
_sampler_atexit_registered = False

_LSOF_PEER = re.compile(
    r"(?:->|->\[)(?P<host>[^\]:]+)(?::(?P<port>\d+))?\]?(?:\s*\(|$)"
)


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
    _maybe_start_sampler()
    return True


def stop_egress_sampler() -> None:
    """Stop the background sampler (tests and orderly shutdown)."""
    global _sampler_thread, _sampler_stop
    if _sampler_stop is not None:
        _sampler_stop.set()
    if _sampler_thread is not None and _sampler_thread.is_alive():
        _sampler_thread.join(timeout=5.0)
    _sampler_thread = None
    _sampler_stop = None


def _maybe_start_sampler() -> None:
    global _sampler_thread, _sampler_stop, _sampler_enabled, _sampler_atexit_registered
    if _sampler_enabled or _log_path is None:
        return
    if not _sampler_backend_available():
        print(
            "egress sampler: lsof and /proc/net unavailable; audit-hook only",
            file=sys.stderr,
        )
        return
    interval = _sampler_interval_s()
    _sampler_stop = threading.Event()
    _sampler_thread = threading.Thread(
        target=_sampler_loop,
        args=(interval,),
        name="hearth-egress-sampler",
        daemon=True,
    )
    _sampler_thread.start()
    _sampler_enabled = True
    if not _sampler_atexit_registered:
        atexit.register(stop_egress_sampler)
        _sampler_atexit_registered = True


def _sampler_interval_s() -> float:
    raw = os.environ.get(_SAMPLER_INTERVAL_ENV, "1.0").strip()
    try:
        value = float(raw)
    except ValueError:
        value = 1.0
    return max(0.1, value)


def _sampler_backend_available() -> bool:
    if shutil_which("lsof"):
        return True
    return Path("/proc/net/tcp").is_file()


def shutil_which(cmd: str) -> str | None:
    paths = os.environ.get("PATH", "").split(os.pathsep)
    for directory in paths:
        candidate = Path(directory) / cmd
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _pid_tree(root: int) -> set[int]:
    pending = [root]
    seen: set[int] = set()
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        for child in _child_pids(pid):
            if child not in seen:
                pending.append(child)
    return seen


def _child_pids(parent: int) -> list[int]:
    proc_children = Path(f"/proc/{parent}/task/{parent}/children")
    if proc_children.is_file():
        try:
            text = proc_children.read_text(encoding="utf-8").strip()
        except OSError:
            return []
        if not text:
            return []
        out: list[int] = []
        for piece in text.split():
            try:
                out.append(int(piece))
            except ValueError:
                continue
        return out
    try:
        completed = subprocess.run(
            ["pgrep", "-P", str(parent)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0:
        return []
    children: list[int] = []
    for line in completed.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            children.append(int(line))
    return children


def _sampler_loop(interval: float) -> None:
    assert _sampler_stop is not None
    while not _sampler_stop.wait(interval):
        _sample_once()


def _sample_once() -> None:
    if _log_path is None:
        return
    root = os.getpid()
    pids = sorted(_pid_tree(root))
    connections = _connections_via_lsof(pids)
    if connections is None:
        connections = _connections_via_proc(pids)
    if not connections:
        return
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    lines: list[str] = []
    for host, port, pid in connections:
        record = {
            "ts": ts,
            "host": host,
            "port": port,
            "resolved": host,
            "pid": pid,
            "source": "sampler",
        }
        lines.append(json.dumps(record, separators=(",", ":")) + "\n")
    with _lock:
        with _log_path.open("a", encoding="utf-8") as fh:
            fh.writelines(lines)


def _connections_via_lsof(pids: list[int]) -> list[tuple[str, int, int]] | None:
    lsof = shutil_which("lsof")
    if not lsof or not pids:
        return None if lsof is None else []
    cmd = [lsof, "-nP", "-i", "-a"]
    for pid in pids:
        cmd.extend(["-p", str(pid)])
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if completed.returncode not in (0, 1):
        return None
    return _parse_lsof_output(completed.stdout)


def _parse_lsof_output(stdout: str) -> list[tuple[str, int, int]]:
    found: list[tuple[str, int, int]] = []
    for line in stdout.splitlines():
        if "->" not in line:
            continue
        parts = line.split()
        if len(parts) < 2 or not parts[1].isdigit():
            continue
        pid = int(parts[1])
        peer = _parse_lsof_peer(line)
        if peer is None:
            continue
        host, port = peer
        found.append((host, port, pid))
    return found


def _parse_lsof_peer(line: str) -> tuple[str, int] | None:
    arrow = line.find("->")
    if arrow < 0:
        return None
    fragment = line[arrow:]
    match = _LSOF_PEER.search(fragment)
    if not match:
        return None
    host = match.group("host")
    port_raw = match.group("port")
    if not port_raw:
        return None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        port = int(port_raw)
    except ValueError:
        return None
    return host, port


def _connections_via_proc(pids: list[int]) -> list[tuple[str, int, int]]:
    found: list[tuple[str, int, int]] = []
    for pid in pids:
        for path in (f"/proc/{pid}/net/tcp", f"/proc/{pid}/net/tcp6"):
            proc_file = Path(path)
            if not proc_file.is_file():
                continue
            try:
                text = proc_file.read_text(encoding="utf-8")
            except OSError:
                continue
            found.extend(_parse_proc_net_tcp(text, pid))
    return found


def _parse_proc_net_tcp(text: str, pid: int) -> list[tuple[str, int, int]]:
    rows: list[tuple[str, int, int]] = []
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 4:
            continue
        if cols[3] != "01":
            continue
        rem = cols[2]
        host, port = _hex_peer(rem)
        if host is None or port is None:
            continue
        rows.append((host, port, pid))
    return rows


def _hex_peer(rem: str) -> tuple[str | None, int | None]:
    host_hex, port_hex = rem.split(":")
    try:
        port = int(port_hex, 16)
    except ValueError:
        return None, None
    try:
        raw = bytes.fromhex(host_hex)
    except ValueError:
        return None, None
    if len(raw) == 4:
        host = ".".join(str(b) for b in raw[::-1])
        return host, port
    if len(raw) == 16:
        host = ipaddress.IPv6Address(raw).compressed
        return host, port
    return None, None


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
        "source": "audit-hook",
    }
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with _lock:
        with _log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)


def summarize(log_path: Path | str) -> int:
    """Print destination counts; exit code 1 if any destination is outside local Ollama."""
    path = Path(log_path)
    by_source: dict[str, Counter[tuple[str, int]]] = defaultdict(Counter)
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
            source = str(row.get("source") or "audit-hook")
            by_source[source][(host, port)] += 1

    merged: Counter[tuple[str, int]] = Counter()
    for counter in by_source.values():
        merged.update(counter)

    order = ["audit-hook", "sampler"]
    for source in order:
        counter = by_source.get(source)
        if not counter:
            continue
        print(f"--- {source} ---")
        _print_counts(counter)

    for source in sorted(by_source):
        if source in order:
            continue
        print(f"--- {source} ---")
        _print_counts(by_source[source])

    if merged:
        print("--- combined ---")
        unexpected = _print_counts(merged)
    else:
        unexpected = []
        print("(no connections logged)")

    if unexpected:
        print(
            "EGRESS_FAIL: destinations other than 127.0.0.1:11434 or ::1:11434",
            file=sys.stderr,
        )
        return 1
    return 0


def _print_counts(counts: Counter[tuple[str, int]]) -> list[tuple[str, int, int]]:
    unexpected: list[tuple[str, int, int]] = []
    for (host, port), n in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        label = f"{host}:{port}"
        flag = "" if (host, port) in _ALLOWED else "  ** unexpected"
        print(f"{n:5d}  {label}{flag}")
        if (host, port) not in _ALLOWED:
            unexpected.append((host, port, n))
    return unexpected


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "summarize":
        raise SystemExit(summarize(args[1]))
    print(f"usage: python -m hearth_daemon.egress summarize <log-path>", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    main()