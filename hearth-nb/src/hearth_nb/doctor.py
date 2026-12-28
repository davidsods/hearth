"""Health check for the hearth-nb interpreter (`python -m hearth_nb doctor`)."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from hearth_nb.python_runtime import require_supported_python


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str


def _check_python(version: tuple[int, ...]) -> CheckResult:
    try:
        require_supported_python(version)
    except SystemExit:
        text = ".".join(str(part) for part in version[:3])
        return CheckResult(
            name="python",
            ok=False,
            detail=f"venv-nb Python {text} is outside >=3.11,<3.15.",
        )
    text = ".".join(str(part) for part in version[:3])
    return CheckResult(
        name="python",
        ok=True,
        detail=f"venv-nb Python {text} is within >=3.11,<3.15.",
    )


def _hearth_data_dir() -> Path:
    from hearth_nb.settings import get_settings

    return get_settings().data_dir.expanduser()


def _check_data_dir_writable() -> CheckResult:
    base = _hearth_data_dir()
    nb_dir = base / "nb"
    try:
        nb_dir.mkdir(parents=True, exist_ok=True)
        probe = nb_dir / ".hearth_doctor_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        return CheckResult(
            name="data_dir",
            ok=False,
            detail=f"Cannot write under {nb_dir} ({exc}).",
        )
    return CheckResult(
        name="data_dir",
        ok=True,
        detail=f"Data directory is writable ({nb_dir}).",
    )


def _check_telegram_token_source() -> CheckResult:
    from hearth_nb.cutover import assert_resolved_source_allowed
    from hearth_nb.telegram_token_source import resolve_nb_telegram_token_source

    try:
        ref = resolve_nb_telegram_token_source()
        if ref is None:
            return CheckResult(
                name="telegram_token",
                ok=False,
                detail="No Telegram bot token source is configured.",
            )
        assert_resolved_source_allowed()
    except (RuntimeError, ValueError) as exc:
        return CheckResult(name="telegram_token", ok=False, detail=str(exc))
    return CheckResult(
        name="telegram_token",
        ok=True,
        detail="Telegram token source is configured.",
    )


def _check_os_egress_sandbox() -> CheckResult:
    from hearth_nb.os_egress import os_egress_enforce_enabled
    from hearth_nb.os_egress import sandbox_active

    if not os_egress_enforce_enabled():
        return CheckResult(
            name="os_egress_sandbox",
            ok=True,
            detail="OS egress enforcement is off (default).",
        )
    if sys.platform != "darwin":
        return CheckResult(
            name="os_egress_sandbox",
            ok=False,
            detail="HEARTH_NB_OS_EGRESS_ENFORCE is set but requires macOS.",
        )
    if sandbox_active():
        return CheckResult(
            name="os_egress_sandbox",
            ok=True,
            detail="Process is running under the OS egress sandbox wrapper.",
        )
    return CheckResult(
        name="os_egress_sandbox",
        ok=False,
        detail=(
            "HEARTH_NB_OS_EGRESS_ENFORCE is on without HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE; "
            "start via scripts/hearth-nb-os-egress-wrap.sh (LaunchAgent template)."
        ),
    )


def _check_local_backup() -> CheckResult:
    from hearth_nb.store.backup import backup_status, nb_backup_enabled

    summary = backup_status(_hearth_data_dir())
    count = int(summary["count"])
    latest = summary.get("latest_backup_at")
    if not nb_backup_enabled():
        return CheckResult(
            name="local_backup",
            ok=True,
            detail="Automatic hearth.db backup is off (HEARTH_NB_BACKUP_ENABLED).",
        )
    if count == 0:
        return CheckResult(
            name="local_backup",
            ok=True,
            detail="Backup enabled; no hearth.db backups on disk yet.",
        )
    return CheckResult(
        name="local_backup",
        ok=True,
        detail=f"{count} hearth.db backup(s); latest {latest}.",
    )


def _check_mac_permissions() -> CheckResult:
    from hearth_nb.permission_check.flags import nb_permission_check_enabled
    from hearth_nb.permission_check.probe import format_permission_report
    from hearth_nb.permission_check.probe import probe_permissions

    if not nb_permission_check_enabled():
        return CheckResult(
            name="mac_permissions",
            ok=True,
            detail="Permission check is off (HEARTH_NB_PERMISSION_CHECK_ENABLED).",
        )
    report = probe_permissions()
    body = format_permission_report(report)
    if sys.platform != "darwin":
        blocking = [e for e in report.entries if e.state in {"denied", "not_determined"}]
    else:
        blocking = [e for e in report.entries if e.state != "granted"]
    return CheckResult(
        name="mac_permissions",
        ok=not blocking,
        detail=body,
    )


def _check_ollama_loopback() -> CheckResult:
    from hearth_nb.app import load_settings
    from hearth_nb.status_cli import _loopback_ollama_root

    try:
        settings = load_settings()
        root = _loopback_ollama_root(settings.ollama_base_url)
    except ValueError as exc:
        return CheckResult(name="ollama", ok=False, detail=str(exc))
    try:
        from hearth_nb.http_egress import httpx_client_extra_kwargs

        with httpx.Client(
            timeout=5.0,
            follow_redirects=False,
            **httpx_client_extra_kwargs(loopback=True),
        ) as client:
            response = client.get(f"{root}/api/tags")
            response.raise_for_status()
    except httpx.HTTPError as exc:
        return CheckResult(
            name="ollama",
            ok=False,
            detail=f"Ollama is not reachable on loopback ({exc}).",
        )
    return CheckResult(name="ollama", ok=True, detail="Ollama is reachable on loopback.")


def _check_browser() -> CheckResult:
    from hearth_nb.browser.install import INSTALL_COMMAND, chromium_installed

    detail = (
        "Hearth's browser (Chromium) is installed." if chromium_installed()
        # Hearth still reads simple pages without it, so this doesn't fail the health check.
        else f"Hearth's browser (Chromium) is not installed. Run: {INSTALL_COMMAND}"
    )
    return CheckResult(name="browser", ok=True, detail=detail)


def run_doctor(
    version: tuple[int, ...] | None = None,
    *,
    checks: list[Callable[[], CheckResult]] | None = None,
) -> int:
    """Run pre-cutover health checks. Output JSON on stdout; failures go to stderr."""
    ver = tuple(version) if version is not None else tuple(sys.version_info[:3])
    from hearth_nb.browser.flags import nb_browser_enabled
    from hearth_nb.permission_check.flags import nb_permission_check_enabled
    from hearth_nb.store.backup import nb_backup_enabled

    default_checks: list[Callable[[], CheckResult]] = [
        lambda: _check_python(ver),
        _check_os_egress_sandbox,
        _check_telegram_token_source,
        _check_data_dir_writable,
    ]
    if nb_permission_check_enabled():
        default_checks.append(_check_mac_permissions)
    if nb_backup_enabled():
        default_checks.append(_check_local_backup)
    if nb_browser_enabled():
        default_checks.append(_check_browser)
    default_checks.append(_check_ollama_loopback)
    runners = checks or default_checks
    results = [runner() for runner in runners]
    ok = all(item.ok for item in results)
    payload: dict[str, Any] = {
        "ok": ok,
        "checks": [{"name": item.name, "ok": item.ok, "detail": item.detail} for item in results],
    }
    if nb_permission_check_enabled():
        from hearth_nb.permission_check.probe import probe_permissions

        from hearth_nb.permission_check.messages import process_context_for_doctor

        report = probe_permissions()
        payload["permissions"] = {
            "process": process_context_for_doctor(report.process),
            "items": [{"kind": e.kind, "state": e.state, "fix": e.fix} for e in report.entries],
        }
    json.dump(payload, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if not ok:
        for item in results:
            if not item.ok:
                print(item.detail, file=sys.stderr)
        return 1
    return 0