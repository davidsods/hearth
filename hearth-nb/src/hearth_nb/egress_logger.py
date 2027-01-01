"""hearth-nb egress audit hook + process sampler (HEA-163; stdlib only, no hearth_daemon).

Port of ``hearth_daemon.egress`` with per-tool-call ``tool_call_id`` on audit-hook lines.
Sampler lines omit ``tool_call_id``; HEA-161 summarize matches them to an open tool span
by pid plus ``egress_hosts`` declared on the tool-start row (DNS/IP caveat in egress_policy).
"""

from __future__ import annotations

import atexit
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from hearth_nb.egress_policy import current_tool_call_id
from hearth_nb.egress_policy import peek_egress_caller_for_connect

_ENV = "HEARTH_EGRESS_LOG"
_SAMPLER_INTERVAL_ENV = "HEARTH_EGRESS_SAMPLER_INTERVAL"

_log_path: Path | None = None
_lock = threading.Lock()
_hostname_lookups: set[tuple[str, int]] = set()
_hook_installed = False

_sampler_thread: threading.Thread | None = None
_sampler_stop: threading.Event | None = None
_sampler_enabled = False
_sampler_atexit_registered = False

# host:port, where host is either a bracketed IPv6 literal ("[::1]") or a run of
# non-colon, non-space characters (IPv4 or hostname).
_LSOF_ENDPOINT = re.compile(r"(?P<host>\[[^\]]+\]|[^:\s]+):(?P<port>\d+)")


def _endpoint_label(host: str, port: int) -> str:
    """Stable local endpoint label; brackets keep IPv6 address/port unambiguous."""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def append_egress_record(record: dict[str, Any]) -> bool:
    """Append one JSON object to ``HEARTH_EGRESS_LOG`` when configured."""
    path = _log_path
    if path is None:
        raw = os.environ.get(_ENV, "").strip()
        if not raw:
            return False
        path = Path(raw).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
    if "ts" not in record:
        record = {
            **record,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with _lock:
        with _append_handle(path) as fh:
            fh.write(line)
    return True


def _bare_host(host: str) -> bool:
    if len(host) > 253:
        return False
    if ":" in host:
        # IPv6 literals are bare here. Zone IDs and bracketed URL hosts are excluded.
        if "%" in host:
            return False
        try:
            ipaddress.IPv6Address(host)
            return True
        except ValueError:
            return False
    return all(
        re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
        for label in host.split(".")
    )


def read_page_fetch_history() -> list[dict[str, str | int]] | None:
    """Project completed web requests for the Mac privacy view."""
    raw = os.environ.get(_ENV, "").strip()
    if not raw:
        return None
    rows: list[dict[str, str | int]] = []
    reasons = {
        "fetch_web_page": "Opened a web page",
        "search_web_duckduckgo_html": "Searched the web",
    }
    try:
        path = Path(raw).expanduser()
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as log:
            if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
                return None
            for line in log:
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                # This phase is written after the HTTP request returns a response.
                if not isinstance(record, dict) or (
                    record.get("kind"), record.get("phase")
                ) != ("tool", "request"):
                    continue
                reason = record.get("reason")
                if not isinstance(reason, str) or reason not in reasons:
                    continue
                host, ts = record.get("host"), record.get("ts")
                if not isinstance(host, str) or not _bare_host(host):
                    continue
                if not isinstance(ts, str) or not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", ts
                ):
                    continue
                try:
                    instant = datetime.fromisoformat(ts)
                except ValueError:
                    continue
                rows.append({"timestamp": int(instant.timestamp()), "host": host, "reason": reasons[reason]})
    except (OSError, ValueError, RuntimeError):
        return None
    return rows


def _append_handle(path: Path):
    """Append handle for the audit log; a research-fixture lane refuses a swapped-in symlink."""
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import fixture_open_append

        return fixture_open_append(path, label="egress log")
    return path.open("a", encoding="utf-8")


def clear_egress_audit_session() -> None:
    """Drop in-process audit state (tests; audit hook itself cannot be removed)."""
    global _log_path
    with _lock:
        _log_path = None
        _hostname_lookups.clear()


def maybe_install_egress_logger() -> bool:
    """Enable audit logging when HEARTH_EGRESS_LOG is set. No-op when unset."""
    global _log_path, _hook_installed
    # HEA-330: contain (and pin) the log path before creating dirs or logging.
    # Import only when the fixture is configured so non-fixture startup stays stdlib-only.
    if os.environ.get("HEARTH_NB_RESEARCH_FIXTURE", "").strip():
        from hearth_nb.research_fixture import check_research_fixture_before_token_lookup

        check_research_fixture_before_token_lookup()
    raw = os.environ.get(_ENV, "").strip()
    if _hook_installed:
        if _log_path is not None:
            return True
        if not raw:
            return False
        _log_path = Path(raw).expanduser()
        _log_path.parent.mkdir(parents=True, exist_ok=True)
        return True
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
        name="hearth-nb-egress-sampler",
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
    if _shutil_which("lsof"):
        return True
    return Path("/proc/net/tcp").is_file()


def _shutil_which(cmd: str) -> str | None:
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(directory) / cmd
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def pid_tree(root: int) -> frozenset[int]:
    """Process tree for ``root`` (root plus descendants); for old-engine scope sampling."""
    return frozenset(_pid_tree(root))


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
    return [int(line) for line in completed.stdout.splitlines() if line.strip().isdigit()]


def _sampler_loop(interval: float) -> None:
    assert _sampler_stop is not None
    while not _sampler_stop.wait(interval):
        _sample_once()


def _sample_once() -> None:
    if _log_path is None:
        return
    pids = sorted(_pid_tree(os.getpid()))
    connections = _connections_via_lsof(pids)
    if connections is None:
        connections = _connections_via_proc(pids)
    if not connections:
        return
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    lines: list[str] = []
    for host, port, pid, local_endpoint, socket_id in connections:
        if _is_local_resolver_connect(host, port):
            continue
        record: dict[str, Any] = {
            "ts": ts,
            "host": host,
            "port": port,
            "resolved": host,
            "pid": pid,
            "source": "sampler",
            "engine": "nb",
        }
        if local_endpoint is not None:
            record["local_endpoint"] = local_endpoint
        if socket_id is not None:
            record["socket_id"] = socket_id
        lines.append(json.dumps(record, separators=(",", ":")) + "\n")
    with _lock:
        with _append_handle(_log_path) as fh:
            fh.writelines(lines)


def _connections_via_lsof(pids: list[int]) -> list[tuple[str, int, int, str | None, str | None]] | None:
    lsof = _shutil_which("lsof")
    if not lsof or not pids:
        return None if lsof is None else []
    cmd = [lsof, "-nP", "-i", "-a", *[arg for pid in pids for arg in ("-p", str(pid))]]
    try:
        completed = subprocess.run(
            cmd, capture_output=True, text=True, timeout=10, check=False
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if completed.returncode not in (0, 1):
        return None
    return _parse_lsof_output(completed.stdout)


def _parse_lsof_output(stdout: str) -> list[tuple[str, int, int, str | None, str | None]]:
    found: list[tuple[str, int, int, str | None, str | None]] = []
    for line in stdout.splitlines():
        if "->" not in line:
            continue
        parts = line.split()
        if len(parts) < 2 or not parts[1].isdigit():
            continue
        connection = _parse_lsof_connection(line)
        if connection is None:
            continue
        host, port, local_endpoint = connection
        # lsof -i columns: COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME.
        socket_id = parts[5] if len(parts) > 5 and parts[5].startswith("0x") else None
        found.append((host, port, int(parts[1]), local_endpoint, socket_id))
    return found


def _parse_lsof_connection(line: str) -> tuple[str, int, str | None] | None:
    """Peer host/port plus local endpoint; local is None if lsof's local side is unparsable."""
    arrow = line.find("->")
    if arrow < 0:
        return None
    peer_match = _LSOF_ENDPOINT.match(line[arrow + 2 :])
    if peer_match is None:
        return None
    peer_host = peer_match.group("host").strip("[]")
    local_matches = list(_LSOF_ENDPOINT.finditer(line[:arrow]))
    local_endpoint: str | None = None
    if local_matches:
        local_match = local_matches[-1]
        if local_match.end() == arrow:
            local_endpoint = _endpoint_label(
                local_match.group("host").strip("[]"), int(local_match.group("port"))
            )
    return peer_host, int(peer_match.group("port")), local_endpoint


def _connections_via_proc(pids: list[int]) -> list[tuple[str, int, int, str | None, str | None]]:
    found: list[tuple[str, int, int, str | None, str | None]] = []
    for pid in pids:
        for path in (f"/proc/{pid}/net/tcp", f"/proc/{pid}/net/tcp6"):
            proc_file = Path(path)
            if not proc_file.is_file():
                continue
            try:
                found.extend(_parse_proc_net_tcp(proc_file.read_text(encoding="utf-8"), pid))
            except OSError:
                continue
    return found


def _parse_proc_net_tcp(text: str, pid: int) -> list[tuple[str, int, int, str | None, str | None]]:
    rows: list[tuple[str, int, int, str | None, str | None]] = []
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 4 or cols[3] != "01":
            continue
        host, port = _hex_peer(cols[2])
        local_host, local_port = _hex_peer(cols[1])
        if host is not None and port is not None:
            local_endpoint = (
                _endpoint_label(local_host, local_port)
                if local_host is not None and local_port is not None
                else None
            )
            inode = cols[9] if len(cols) > 9 and cols[9].isdigit() else None
            rows.append((host, port, pid, local_endpoint, f"inode:{inode}" if inode else None))
    return rows


def _hex_peer(rem: str) -> tuple[str | None, int | None]:
    host_hex, port_hex = rem.split(":")
    try:
        port = int(port_hex, 16)
        raw = bytes.fromhex(host_hex)
    except ValueError:
        return None, None
    if len(raw) == 4:
        return ".".join(str(b) for b in raw[::-1]), port
    if len(raw) == 16:
        return ipaddress.IPv6Address(raw).compressed, port
    return None, None


def _is_local_resolver_connect(host: str, port: int) -> bool:
    """Stub-resolver connects (systemd-resolved on 127.0.0.53:53) are not egress."""
    if port != 53:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _peer_host_port(address: Any) -> tuple[str, int] | None:
    if not isinstance(address, tuple) or len(address) < 2:
        return None
    host, port = address[0], address[1]
    if isinstance(host, str) and isinstance(port, int):
        return host, port
    return None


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
    if _is_local_resolver_connect(host, port):
        return
    try:
        ipaddress.ip_address(host)
        resolved: str | None = host
    except ValueError:
        resolved = host if (host, port) in _hostname_lookups else None
    record: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": host,
        "port": port,
        "resolved": resolved,
        "pid": os.getpid(),
        "source": "audit-hook",
        "engine": "nb",
    }
    call_id = current_tool_call_id()
    if call_id:
        record["tool_call_id"] = call_id
    caller = peek_egress_caller_for_connect(host, port)
    if caller:
        record["caller"] = caller
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with _lock:
        with _append_handle(_log_path) as fh:
            fh.write(line)
