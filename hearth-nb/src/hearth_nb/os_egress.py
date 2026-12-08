"""macOS OS-level egress enforcement for hearth-nb (HEA-242; stdlib only).

Uses ``sandbox-exec`` with a generated Seatbelt (SBPL) profile: deny-by-default
with loopback Ollama, a localhost CONNECT egress proxy port, and mDNSResponder
for DNS. Optional ``*:443`` / ``*:80`` wildcards are opt-in only. Per-host
allowlisting is enforced in-process and in the proxy; macOS Seatbelt does not
accept non-loopback IP literals in ``remote ip``. No GPL/AGPL deps; subprocesses
inherit the sandbox.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import socket
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlparse

from hearth_nb.egress_hosts import SEARCH_WEB_BACKEND_HOSTS
from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
from hearth_nb.egress_hosts import WEATHER_API_HOSTS
from hearth_nb.egress_hosts import normalize_egress_host
from hearth_nb.egress_policy import _resolve_host_ips
from hearth_nb.egress_policy import sbpl_egress_proxy_loopback_rules
from hearth_nb.egress_policy import sbpl_loopback_port_allow_rule
from hearth_nb.egress_policy import sbpl_profile_has_wildcard_remote
from hearth_nb.egress_policy import sbpl_remote_egress_port_rules

_LOG = logging.getLogger(__name__)

_ENFORCE_ENV = "HEARTH_NB_OS_EGRESS_ENFORCE"
_SANDBOX_ACTIVE_ENV = "HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE"
_PROFILE_NAME = "os-egress.sb"
_LOG_ENV = "HEARTH_EGRESS_LOG"
_SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")

CRITICAL_PROFILE_HOSTS: frozenset[str] = frozenset({"api.telegram.org"})

_DEFAULT_OLLAMA_PORT = 11434
_DEFAULT_PROXY_PORT = 18443
_WILDCARD_PORTS_ENV = "HEARTH_NB_OS_EGRESS_SBPL_WILDCARD_PORTS"
_PROXY_PORT_ENV = "HEARTH_NB_EGRESS_PROXY_PORT"
_PERMIT_SOCKET_ENV = "HEARTH_NB_EGRESS_PERMIT_SOCKET"

_PROXY_ENV_VARS: frozenset[str] = frozenset({
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
})


class SandboxProfileError(RuntimeError):
    """SBPL profile could not be generated safely."""


def os_egress_enforce_enabled() -> bool:
    raw = os.environ.get(_ENFORCE_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def sandbox_active() -> bool:
    raw = os.environ.get(_SANDBOX_ACTIVE_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def egress_permit_socket_from_env() -> str:
    return os.environ.get(_PERMIT_SOCKET_ENV, "").strip()


def egress_proxy_port_from_env() -> int:
    raw = os.environ.get(_PROXY_PORT_ENV, "").strip()
    if raw:
        try:
            port = int(raw)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass
    return _DEFAULT_PROXY_PORT


def os_egress_sbpl_wildcard_ports_enabled() -> bool:
    """Opt-in ``*:443`` / ``*:80`` SBPL backstop (default off; prefer localhost proxy)."""
    raw = os.environ.get(_WILDCARD_PORTS_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def ollama_loopback_port_from_env() -> int:
    """Infer Ollama TCP port from ``HEARTH_OLLAMA_BASE_URL`` (default 11434)."""
    raw = os.environ.get("HEARTH_OLLAMA_BASE_URL", "").strip()
    if not raw:
        return _DEFAULT_OLLAMA_PORT
    parsed = urlparse(raw)
    if parsed.port is not None:
        return int(parsed.port)
    return _DEFAULT_OLLAMA_PORT


def require_os_egress_sandbox_when_enforced() -> None:
    """Refuse to run hearth-nb when OS enforce is on but the sandbox wrapper did not start us."""
    if not os_egress_enforce_enabled():
        return
    if sys.platform != "darwin":
        print(
            f"{_ENFORCE_ENV} is set but OS egress sandbox requires macOS.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if sandbox_active():
        return
    print(
        f"{_ENFORCE_ENV} is enabled but {_SANDBOX_ACTIVE_ENV} is not set; "
        "refusing to start outside scripts/hearth-nb-os-egress-wrap.sh.",
        file=sys.stderr,
    )
    raise SystemExit(2)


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


def loopback_ollama_allow_rules(ollama_port: int) -> list[str]:
    """Seatbelt rules for Ollama on loopback only (no broad ``local ip *``)."""
    port = int(ollama_port)
    return [
        "; Loopback egress: Ollama inference only (macOS SBPL requires localhost, not IP literals).",
        sbpl_loopback_port_allow_rule(port),
    ]


def baseline_policy_allows_plain_http_remote() -> bool:
    """True when declared infrastructure may use cleartext HTTP on port 80."""
    return False


def render_sandbox_profile(
    *,
    allow_remote_hosts: bool = True,
    allow_plain_http_remote: bool | None = None,
    ollama_port: int = _DEFAULT_OLLAMA_PORT,
    proxy_port: int | None = None,
    permit_socket_path: str | None = None,
    use_wildcard_remote_ports: bool | None = None,
) -> str:
    """Return SBPL text: deny default; loopback Ollama + proxy; optional wildcard ports."""
    if proxy_port is None:
        proxy_port = egress_proxy_port_from_env()
    if permit_socket_path is None:
        permit_socket_path = egress_permit_socket_from_env()
    if use_wildcard_remote_ports is None:
        use_wildcard_remote_ports = os_egress_sbpl_wildcard_ports_enabled()
    if allow_plain_http_remote is None:
        allow_plain_http_remote = (
            baseline_policy_allows_plain_http_remote() if allow_remote_hosts else False
        )
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process*)",
        "(allow signal (target self))",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow iokit-open)",
        "(allow file-read* file-write* file-ioctl file-map-executable)",
    ]
    if allow_remote_hosts and not use_wildcard_remote_ports:
        lines.extend(
            sbpl_egress_proxy_loopback_rules(
                proxy_port=int(proxy_port),
                ollama_port=int(ollama_port),
            )
        )
        if permit_socket_path:
            from hearth_nb.egress_proxy import permit_socket_sbpl_rule

            lines.append("; Permit IPC (authenticated Unix socket to egress proxy sibling).")
            lines.append(permit_socket_sbpl_rule(permit_socket_path))
    elif allow_remote_hosts and use_wildcard_remote_ports:
        lines.extend(loopback_ollama_allow_rules(ollama_port))
        lines.extend(
            sbpl_remote_egress_port_rules(
                allow_https=True,
                allow_plain_http=allow_plain_http_remote,
            )
        )
    else:
        lines.extend(loopback_ollama_allow_rules(ollama_port))
    lines.append("(deny network-outbound)")
    lines.append("")
    return "\n".join(lines)


def profile_omits_per_ip_remote_rules(text: str) -> bool:
    """True when the profile does not contain invalid numeric ``remote ip`` hosts."""
    return re.search(r'\(allow network-outbound \(remote ip "[0-9a-f:.]+"\)\)', text) is None


def profile_disallows_broad_loopback(text: str) -> bool:
    """True when the profile does not contain a catch-all loopback allow."""
    return '(allow network-outbound (local ip "*"))' not in text


def profile_includes_ollama_loopback(text: str, ollama_port: int) -> bool:
    port = int(ollama_port)
    return (
        sbpl_loopback_port_allow_rule(port) in text
        and profile_disallows_broad_loopback(text)
        and "127.0.0.1" not in text
        and "[::1]" not in text
    )


def profile_includes_egress_proxy_loopback(text: str, proxy_port: int) -> bool:
    return sbpl_loopback_port_allow_rule(int(proxy_port)) in text


def profile_excludes_wildcard_remote_ports(text: str) -> bool:
    return not sbpl_profile_has_wildcard_remote(text)


def _host_resolution_report(
    hosts: Iterable[str],
) -> dict[str, frozenset[str]]:
    report: dict[str, frozenset[str]] = {}
    for host in hosts:
        normalized = normalize_egress_host(host)
        if normalized:
            report[normalized] = _resolve_host_ips(normalized)
    return report


def validate_profile_host_resolution(
    resolution: dict[str, frozenset[str]],
    *,
    critical_hosts: frozenset[str] = CRITICAL_PROFILE_HOSTS,
) -> None:
    """Warn on empty non-critical hosts; fail when a critical host does not resolve."""
    for host, ips in sorted(resolution.items()):
        if ips:
            continue
        if host in critical_hosts:
            raise SandboxProfileError(
                f"critical egress host {host!r} resolved to no addresses; "
                "refusing to write OS egress profile"
            )
        _LOG.warning("OS egress profile: host %r resolved to no addresses (skipped)", host)


def default_profile_path() -> Path:
    data = os.environ.get("HEARTH_DATA_DIR", "").strip()
    if data:
        return Path(data).expanduser() / _PROFILE_NAME
    return Path(os.environ.get("TMPDIR", "/tmp")) / "hearth-nb-os-egress.sb"


def remove_sandbox_profile(path: Path | None = None) -> bool:
    """Remove generated SBPL when OS egress is disabled (best-effort)."""
    target = path if path is not None else default_profile_path()
    target = target.expanduser()
    if target.is_file():
        target.unlink()
        return True
    return False


def write_sandbox_profile(
    path: Path,
    *,
    extra_hosts: Iterable[str] = (),
    ollama_port: int | None = None,
) -> Path:
    if ollama_port is None:
        effective_port = ollama_loopback_port_from_env()
    else:
        effective_port = int(ollama_port)
    hosts = baseline_infrastructure_hosts() | frozenset(extra_hosts)
    resolution = _host_resolution_report(hosts)
    validate_profile_host_resolution(resolution)
    allow_remote = bool(hosts)
    text = render_sandbox_profile(
        allow_remote_hosts=allow_remote,
        ollama_port=effective_port,
        proxy_port=egress_proxy_port_from_env(),
        permit_socket_path=egress_permit_socket_from_env(),
    )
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


def log_egress_connect(
    *,
    host: str,
    port: int,
    attribution: str,
    reason: str,
    pid: int | None = None,
) -> None:
    from hearth_nb.egress_logger import append_egress_record

    append_egress_record(
        {
            "kind": "egress_connect",
            "host": host,
            "port": port,
            "layer": "proxy",
            "attribution": attribution,
            "detail": reason,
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
    try:
        path = write_sandbox_profile(Path(args.path), extra_hosts=extra)
    except SandboxProfileError as exc:
        print(str(exc), file=sys.stderr)
        return 1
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