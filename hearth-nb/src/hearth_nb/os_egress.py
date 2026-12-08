"""macOS OS-level egress enforcement for hearth-nb (HEA-242; stdlib only).

Uses ``sandbox-exec`` with a generated Seatbelt (SBPL) profile: loopback plus
baseline infrastructure IPs resolved at profile write time. No GPL/AGPL deps and
no Apple Network Extension entitlement; subprocesses inherit the sandbox.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path

from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS
from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
from hearth_nb.egress_hosts import WEATHER_API_HOSTS
from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_policy import _resolve_host_ips

_ENFORCE_ENV = "HEARTH_NB_OS_EGRESS_ENFORCE"
_PROFILE_NAME = "os-egress.sb"
_LOG_ENV = "HEARTH_EGRESS_LOG"
_SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")


def os_egress_enforce_enabled() -> bool:
    raw = os.environ.get(_ENFORCE_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def baseline_infrastructure_hosts() -> frozenset[str]:
    merged = (
        set(SEARCH_WEB_BACKEND_HOSTS)
        | set(TELEGRAM_API_HOSTS)
        | set(WEATHER_API_HOSTS)
    )
    return frozenset(sorted(merged))


def resolve_baseline_allowlist_ips(
    *,
    extra_hosts: Iterable[str] = (),
) -> frozenset[str]:
    ips: set[str] = set()
    for host in baseline_infrastructure_hosts() | frozenset(extra_hosts):
        normalized = normalize_egress_host(host)
        if normalized:
            ips.update(_resolve_host_ips(normalized))
    return frozenset(sorted(ips))


def render_sandbox_profile(
    allowed_remote_ips: frozenset[str],
    *,
    ollama_port: int = 11434,
) -> str:
    """Return SBPL text: deny unattributed remote egress; allow loopback + allowlist."""
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process*)",
        "(allow signal (target self))",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow iokit-open)",
        "(allow file-read* file-write* file-ioctl file-map-executable)",
        '; loopback (Ollama at 127.0.0.1/::1 and local services)',
        '(allow network-outbound (local ip "*"))',
        f"; Ollama loopback port {ollama_port} (explicit for auditors)",
        f'(allow network-outbound (remote tcp "localhost:{ollama_port}"))',
        f'(allow network-outbound (remote tcp "127.0.0.1:{ollama_port}"))',
    ]
    for ip in sorted(allowed_remote_ips):
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            continue
        lines.append(f'(allow network-outbound (remote ip "{ip}"))')
    lines.append("(deny network-outbound)")
    lines.append("")
    return "\n".join(lines)


def default_profile_path() -> Path:
    data = os.environ.get("HEARTH_DATA_DIR", "").strip()
    if data:
        return Path(data).expanduser() / _PROFILE_NAME
    return Path(os.environ.get("TMPDIR", "/tmp")) / "hearth-nb-os-egress.sb"


def write_sandbox_profile(
    path: Path,
    *,
    extra_hosts: Iterable[str] = (),
    ollama_port: int = 11434,
) -> Path:
    ips = resolve_baseline_allowlist_ips(extra_hosts=extra_hosts)
    text = render_sandbox_profile(ips, ollama_port=ollama_port)
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def sandbox_exec_argv(argv: list[str], profile: Path) -> list[str]:
    if not _SANDBOX_EXEC.is_file():
        raise FileNotFoundError(f"sandbox-exec missing at {_SANDBOX_EXEC}")
    return [str(_SANDBOX_EXEC), "-f", str(profile), *argv]


def log_egress_blocked(
    *,
    host: str,
    port: int,
    layer: str,
    detail: str,
    pid: int | None = None,
) -> None:
    from hearth_nb.egress_logger import append_egress_record

    append_egress_record(
        {
            "kind": "egress_blocked",
            "host": host,
            "port": port,
            "layer": layer,
            "detail": detail,
            "pid": pid if pid is not None else os.getpid(),
            "source": "os-egress",
            "engine": "nb",
        }
    )


def _try_connect(host: str, port: int, *, timeout: float = 2.0) -> OSError | None:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return None
    except OSError as exc:
        return exc


def probe_connect(host: str, port: int, *, layer: str = "os") -> bool:
    """Try TCP connect; log ``egress_blocked`` and return False when refused."""
    exc = _try_connect(host, port)
    if exc is None:
        return True
    log_egress_blocked(host=host, port=port, layer=layer, detail=str(exc))
    return False


def run_under_os_sandbox(argv: list[str], profile: Path) -> subprocess.CompletedProcess[str]:
    wrapped = sandbox_exec_argv(argv, profile)
    return subprocess.run(wrapped, capture_output=True, text=True, check=False)


def _env_flag_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _cli_write_profile(args: argparse.Namespace) -> int:
    extra = [item.strip() for item in args.extra_hosts.split(",") if item.strip()]
    path = write_sandbox_profile(Path(args.path), extra_hosts=extra)
    print(f"wrote {path}", file=sys.stderr)
    return 0


def _cli_probe(args: argparse.Namespace) -> int:
    if not _env_flag_true(_LOG_ENV):
        print(f"{_LOG_ENV} is not set; blocked events will not persist", file=sys.stderr)
    ok = probe_connect(args.host, int(args.port))
    return 0 if ok else 1


def _cli_run_checked(args: argparse.Namespace) -> int:
    if not args.cmd:
        print("usage: run-checked -- cmd...", file=sys.stderr)
        return 2
    proc = subprocess.run(args.cmd, capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        return 0
    detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:500]
    host = args.expect_host or "unknown"
    log_egress_blocked(
        host=host,
        port=int(args.expect_port),
        layer="os",
        detail=detail,
    )
    return int(proc.returncode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="hearth-nb macOS OS egress helpers")
    sub = parser.add_subparsers(dest="command", required=True)

    write_p = sub.add_parser("write-profile", help="Write SBPL profile to a path")
    write_p.add_argument("path", nargs="?", default=str(default_profile_path()))
    write_p.add_argument(
        "--extra-hosts",
        default="",
        help="Comma-separated extra hostnames to resolve into the allowlist",
    )
    write_p.set_defaults(func=_cli_write_profile)

    probe_p = sub.add_parser("probe-connect", help="TCP probe; log egress_blocked on failure")
    probe_p.add_argument("host")
    probe_p.add_argument("port", type=int)
    probe_p.set_defaults(func=_cli_probe)

    run_p = sub.add_parser("run-checked", help="Run a command; log egress_blocked on non-zero exit")
    run_p.add_argument("--expect-host", default="")
    run_p.add_argument("--expect-port", type=int, default=0)
    run_p.add_argument("cmd", nargs=argparse.REMAINDER)
    run_p.set_defaults(func=_cli_run_checked)

    args = parser.parse_args(argv)
    if args.command == "run-checked" and args.cmd[:1] == ["--"]:
        args.cmd = args.cmd[1:]
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())