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


def _check_telegram(settings: Settings) -> CheckResult | None:
    if not settings.channel_telegram_enabled:
        return None
    token = (settings.telegram_bot_token or "").strip()
    if not token:
        return CheckResult(
            name="telegram_token",
            ok=False,
            detail=(
                "HEARTH_TELEGRAM_BOT_TOKEN is not set. "
                "Add a token in Hearth onboarding or .env."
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


def _check_imessage(settings: Settings) -> CheckResult | None:
    if not settings.channel_imessage_enabled:
        return None
    try:
        settings.require_imessage_enabled_config()
    except MissingConfigError as exc:
        return CheckResult(name="imessage", ok=False, detail=str(exc))
    import platform

    if platform.system() != "Darwin":
        return CheckResult(
            name="imessage",
            ok=True,
            detail="Configured (scaffold mode on non-macOS — production requires a Mac).",
        )
    return CheckResult(
        name="imessage",
        ok=True,
        detail=(
            f"Inbox path {settings.imessage_inbox_path}; grant Automation for Messages.app. "
            "See docs/imessage.md."
        ),
    )


def _check_whatsapp(settings: Settings) -> CheckResult | None:
    if not settings.channel_whatsapp_enabled:
        return None
    try:
        settings.require_whatsapp_enabled_config()
    except MissingConfigError as exc:
        return CheckResult(name="whatsapp", ok=False, detail=str(exc))
    host = settings.whatsapp_webhook_host
    sig = "signature validation on" if (settings.whatsapp_app_secret or "").strip() else "no app secret"
    detail = (
        f"Cloud API credentials set. Webhook "
        f"{'enabled' if settings.whatsapp_webhook_enabled else 'disabled'} "
        f"on {host}:{settings.whatsapp_webhook_port}{settings.whatsapp_webhook_path} "
        f"({sig}). Expose via home tunnel — docs/whatsapp-setup.md."
    )
    return CheckResult(name="whatsapp", ok=True, detail=detail)


def _check_channels_enabled(settings: Settings) -> CheckResult:
    if not settings.enabled_channels():
        return CheckResult(
            name="channels",
            ok=False,
            detail="No channels enabled. Set at least one HEARTH_CHANNEL_*_ENABLED=true.",
        )
    return CheckResult(
        name="channels",
        ok=True,
        detail=f"Enabled: {', '.join(settings.enabled_channels())}",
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
    checks.append(_check_channels_enabled(settings))
    for optional in (_check_telegram, _check_imessage, _check_whatsapp):
        result = optional(settings)
        if result is not None:
            checks.append(result)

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

    checks.append(_check_channels_enabled(settings))
    tg = _check_telegram(settings)
    if tg is not None:
        checks.append(tg)
    im = _check_imessage(settings)
    if im is not None:
        checks.append(im)
    wa = _check_whatsapp(settings)
    if wa is not None:
        checks.append(wa)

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