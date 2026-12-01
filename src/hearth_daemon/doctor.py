"""Health checks for the Mac app and local operators (`hearth-daemon --doctor`)."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import asdict, dataclass
from typing import Any

from hearth_daemon.config import MissingConfigError, Settings
from hearth_daemon.ollama_client import OllamaUnavailableError, check_ollama


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str


@dataclass
class DoctorReport:
    ok: bool
    checks: list[CheckResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [asdict(c) for c in self.checks],
        }


def _check_telegram(settings: Settings) -> CheckResult:
    token = (settings.telegram_bot_token or "").strip()
    if not token:
        return CheckResult(
            name="telegram_token",
            ok=False,
            detail=(
                "HEARTH_TELEGRAM_BOT_TOKEN is not set. "
                "Add a token in Hearth onboarding or .env (optional until you start the daemon)."
            ),
        )
    allow = settings.telegram_allowed_chat_ids
    unrestricted = settings.telegram_allow_unrestricted
    if not allow and not unrestricted:
        return CheckResult(
            name="telegram_token",
            ok=True,
            detail=(
                "Token is set. Allowlist is empty — chats denied unless "
                "HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true or chat IDs are set."
            ),
        )
    return CheckResult(
        name="telegram_token",
        ok=True,
        detail="Token and chat policy look configured.",
    )


def _check_data_dir(settings: Settings) -> CheckResult:
    data_dir = settings.data_dir
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return CheckResult(
            name="data_dir",
            ok=False,
            detail=f"Cannot create HEARTH_DATA_DIR at {data_dir}: {exc}",
        )
    return CheckResult(
        name="data_dir",
        ok=True,
        detail=f"Writable data directory at {data_dir.resolve()}",
    )


async def run_doctor_async(settings: Settings | None = None) -> DoctorReport:
    """Run configuration and dependency checks without starting Telegram."""
    settings = settings or Settings()
    checks: list[CheckResult] = []

    checks.append(_check_data_dir(settings))
    checks.append(_check_telegram(settings))

    try:
        await check_ollama(settings)
        checks.append(
            CheckResult(
                name="ollama",
                ok=True,
                detail=f"Ollama reachable (model={settings.ollama_model}).",
            )
        )
    except OllamaUnavailableError as exc:
        checks.append(CheckResult(name="ollama", ok=False, detail=str(exc)))

    ok = all(c.ok for c in checks)
    return DoctorReport(ok=ok, checks=checks)


def run_doctor(settings: Settings | None = None, *, json_output: bool = True) -> int:
    """Print a doctor report and return a process exit code."""
    report = asyncio.run(run_doctor_async(settings))
    if json_output:
        json.dump(report.to_dict(), sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        for check in report.checks:
            mark = "OK" if check.ok else "FAIL"
            sys.stdout.write(f"[{mark}] {check.name}: {check.detail}\n")
    return 0 if report.ok else 1


def run_doctor_partial(settings: Settings | None = None) -> DoctorReport:
    """Doctor without requiring Telegram token (used before onboarding completes)."""
    settings = settings or Settings()
    checks: list[CheckResult] = [_check_data_dir(settings)]

    try:
        token = settings.require_telegram_token()
        _ = token
        checks.append(_check_telegram(settings))
    except MissingConfigError as exc:
        checks.append(
            CheckResult(
                name="telegram_token",
                ok=False,
                detail=str(exc),
            )
        )

    try:
        asyncio.run(check_ollama(settings))
        checks.append(
            CheckResult(
                name="ollama",
                ok=True,
                detail=f"Ollama reachable (model={settings.ollama_model}).",
            )
        )
    except OllamaUnavailableError as exc:
        checks.append(CheckResult(name="ollama", ok=False, detail=str(exc)))

    ok = all(c.ok for c in checks)
    return DoctorReport(ok=ok, checks=checks)