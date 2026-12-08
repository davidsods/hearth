"""Menu-bar status JSON for ``python -m hearth_nb status`` (matches Hearth.app parser)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlparse

import httpx

from hearth_nb.app import HearthSettings, load_settings, require_loopback_ollama_url
from hearth_nb.secret_redaction import redact_secrets

FIX_NONE = "none"
FIX_START_OLLAMA = "start_ollama"
FIX_RESTART_DAEMON = "restart_daemon"
FIX_OPEN_LOGS = "open_logs"
FIX_SETUP_WIZARD = "setup_wizard"

DEFAULT_LAUNCH_AGENT_LABEL = "com.hearth.nb"


class MenuState(StrEnum):
    OFF = "off"
    STARTING = "starting"
    WORKING = "working"
    NEEDS_ATTENTION = "needs_attention"


@dataclass
class CheckDetail:
    ok: bool
    detail: str


@dataclass
class LaunchdSnapshot:
    registered: bool = False
    pid: int | None = None
    runs: int | None = None
    last_exit_status: int | None = None


@dataclass
class RuntimeStatusDocument:
    state: MenuState
    summary: str
    fix_action: str = FIX_NONE
    fix_label: str = ""
    crash_loop: bool = False
    backoff_active: bool = False
    daemon_pid: int | None = None
    daemon_runs: int | None = None
    checks: dict[str, CheckDetail] = field(default_factory=dict)
    last_assistant_reply_at: str | None = None
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "summary": self.summary,
            "fix_action": self.fix_action,
            "fix_label": self.fix_label,
            "crash_loop": self.crash_loop,
            "backoff_active": self.backoff_active,
            "daemon_pid": self.daemon_pid,
            "daemon_runs": self.daemon_runs,
            "last_assistant_reply_at": self.last_assistant_reply_at,
            "updated_at": self.updated_at,
            "checks": {k: asdict(v) for k, v in self.checks.items()},
        }


def read_launchd_snapshot(label: str | None = None) -> LaunchdSnapshot:
    from hearth_nb.settings import get_settings

    env_label = get_settings().launch_agent_label.strip()
    label = (label or env_label or DEFAULT_LAUNCH_AGENT_LABEL).strip()
    uid = os.getuid()
    target = f"gui/{uid}/{label}"
    try:
        proc = subprocess.run(
            ["/bin/launchctl", "print", target],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return LaunchdSnapshot()
    if proc.returncode != 0:
        return LaunchdSnapshot()
    pid: int | None = None
    runs: int | None = None
    last_exit: int | None = None
    for line in proc.stdout.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("pid = "):
            raw = trimmed.removeprefix("pid = ")
            if raw.isdigit() and int(raw) > 0:
                pid = int(raw)
        elif trimmed.startswith("runs = "):
            tail = trimmed.removeprefix("runs = ")
            runs = int(tail) if tail.isdigit() else None
        elif trimmed.startswith("last exit status = "):
            tail = trimmed.removeprefix("last exit status = ")
            last_exit = int(tail) if tail.lstrip("-").isdigit() else None
    return LaunchdSnapshot(registered=True, pid=pid, runs=runs, last_exit_status=last_exit)


def _loopback_ollama_root(url: str) -> str:
    """Host must be 127.0.0.1, ::1, or localhost before any request is made."""
    base = require_loopback_ollama_url(url).rstrip("/")
    if base.endswith("/v1"):
        return base[: -len("/v1")]
    return base


async def check_ollama_model(settings: HearthSettings) -> tuple[CheckDetail, CheckDetail]:
    try:
        root = _loopback_ollama_root(settings.ollama_base_url)
    except ValueError:
        msg = "Ollama base URL must be loopback (127.0.0.1, ::1, or localhost)."
        return CheckDetail(ok=False, detail=msg), CheckDetail(ok=False, detail=msg)
    try:
        # trust_env stays off so HTTP_PROXY cannot send this request off-box.
        # Redirects stay off so a loopback response cannot name another host.
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            response = await client.get(f"{root}/api/tags")
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPError as exc:
        msg = redact_secrets(
            redact_url_userinfo_and_host(f"Ollama is not reachable ({exc}).")
        )
        return CheckDetail(ok=False, detail=msg), CheckDetail(ok=False, detail=msg)
    models = payload.get("models") or []
    names = {str(m.get("name", "")) for m in models if isinstance(m, dict)}
    wanted = settings.ollama_model
    wanted_base = wanted.split(":", 1)[0]
    matched = any(
        name == wanted
        or name.startswith(f"{wanted_base}:")
        or name.split(":", 1)[0] == wanted_base
        for name in names
        if name
    )
    if matched:
        return (
            CheckDetail(ok=True, detail="Ollama is running."),
            CheckDetail(ok=True, detail=f"Model {wanted} is available."),
        )
    return (
        CheckDetail(ok=True, detail="Ollama is running."),
        CheckDetail(
            ok=False,
            detail=f"Model {wanted} is not pulled. Run: ollama pull {wanted}",
        ),
    )


async def check_telegram_token() -> CheckDetail:
    """Same token gate as ``hearth_nb`` telegram: no production token without cutover.

    Test sources and arbitrary files go through ``verify_test_bot_token`` (getMe id
    and username). This does not call Telegram with a production token unless
    cutover already allows that source.
    """
    from hearth_nb.cutover import assert_resolved_source_allowed, nb_cutover_enabled
    from hearth_nb.telegram_token_source import (
        TokenSourceKind,
        explicit_token_file_needs_getme_proof,
        load_token_for_source,
        resolve_nb_telegram_token_source,
        test_daemon_mode,
    )
    from hearth_nb.test_bot_token import verify_test_bot_token

    try:
        ref = resolve_nb_telegram_token_source()
        if ref is None:
            if test_daemon_mode():
                return CheckDetail(
                    ok=False,
                    detail=(
                        "hearth-nb expected a test Telegram token source but none is configured."
                    ),
                )
            if nb_cutover_enabled():
                return CheckDetail(
                    ok=False,
                    detail=(
                        "Telegram bot token is not set. Paste it in the Hearth setup wizard."
                    ),
                )
            return CheckDetail(
                ok=False,
                detail=(
                    "hearth-nb is not allowed to use the production Telegram bot until cutover. "
                    "Configure a test bot under ~/.hearth/test-bot.env."
                ),
            )
        assert_resolved_source_allowed()
        token = load_token_for_source(ref)
        if ref.kind == TokenSourceKind.TEST or explicit_token_file_needs_getme_proof(ref):
            username = verify_test_bot_token(token)
            return CheckDetail(ok=True, detail=f"Telegram bot @{username} verified.")
    except (RuntimeError, ValueError) as exc:
        return CheckDetail(ok=False, detail=str(exc))

    return await _telegram_getme(token)


async def _telegram_getme(token: str) -> CheckDetail:
    """Confirm a production token with getMe.

    urllib, not httpx: httpx logs the request URL, that URL contains the token,
    and ``hearth_nb status`` does not install the Telegram log redaction filter.
    Failures stay generic so an exception string cannot carry the URL.
    """
    from hearth_nb.test_bot_token import _fetch_get_me

    try:
        payload = await asyncio.to_thread(_fetch_get_me, token)
    except Exception:
        return CheckDetail(ok=False, detail="Could not reach Telegram to verify the bot.")
    if not isinstance(payload, dict) or not payload.get("ok"):
        desc = payload.get("description") if isinstance(payload, dict) else "unknown"
        return CheckDetail(
            ok=False,
            detail=redact_secrets(f"Telegram rejected the bot token ({desc})."),
        )
    username = ""
    result = payload.get("result")
    if isinstance(result, dict):
        username = str(result.get("username") or "")
    if username:
        return CheckDetail(ok=True, detail=f"Telegram bot @{username} verified.")
    return CheckDetail(ok=True, detail="Telegram bot token verified.")


_URL_IN_TEXT = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)


def redact_url_userinfo_and_host(text: str) -> str:
    """Remove userinfo and host from any URL in status text.

    A rejected ``HEARTH_OLLAMA_BASE_URL`` can be ``user:password@host``. Status
    must not echo either part.
    """

    def _replace(match: re.Match[str]) -> str:
        parsed = urlparse(match.group(0))
        scheme = parsed.scheme or "http"
        return f"{scheme}://<redacted>"

    return _URL_IN_TEXT.sub(_replace, text)


def _status_for_invalid_ollama_settings(
    snap: LaunchdSnapshot, exc: ValueError
) -> RuntimeStatusDocument:
    detail = redact_url_userinfo_and_host(str(exc))
    daemon_ok = snap.registered and snap.pid is not None and snap.pid > 0
    daemon_detail = (
        f"Daemon process running (pid {snap.pid})."
        if daemon_ok
        else "Daemon is not running (no live process)."
    )
    doc = RuntimeStatusDocument(
        state=MenuState.NEEDS_ATTENTION,
        summary=detail,
        fix_action=FIX_START_OLLAMA,
        fix_label="Start Ollama",
        daemon_pid=snap.pid,
        daemon_runs=snap.runs,
        checks={
            "daemon_process": CheckDetail(ok=daemon_ok, detail=daemon_detail),
            "ollama": CheckDetail(ok=False, detail=detail),
            "model": CheckDetail(ok=False, detail=detail),
            "telegram": CheckDetail(
                ok=False,
                detail="Telegram was not checked because the Ollama URL is not usable.",
            ),
        },
    )
    doc.updated_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    return doc


def _pick_fix(checks: dict[str, CheckDetail], *, crash_loop: bool) -> tuple[str, str]:
    if crash_loop:
        return FIX_OPEN_LOGS, "Open logs"
    if not checks.get("ollama", CheckDetail(ok=True, detail="")).ok:
        return FIX_START_OLLAMA, "Start Ollama"
    if not checks.get("telegram", CheckDetail(ok=True, detail="")).ok:
        return FIX_SETUP_WIZARD, "Open setup wizard"
    if not checks.get("daemon_process", CheckDetail(ok=True, detail="")).ok:
        return FIX_RESTART_DAEMON, "Restart daemon"
    return FIX_NONE, ""


async def build_menu_status() -> RuntimeStatusDocument:
    snap = read_launchd_snapshot()
    try:
        settings = load_settings()
    except ValueError as exc:
        return _status_for_invalid_ollama_settings(snap, exc)
    ollama_check, model_check = await check_ollama_model(settings)
    telegram_check = await check_telegram_token()

    daemon_ok = snap.registered and snap.pid is not None and snap.pid > 0
    daemon_detail = (
        f"Daemon process running (pid {snap.pid})."
        if daemon_ok
        else "Daemon is not running (no live process)."
    )
    if snap.last_exit_status not in (None, 0) and not daemon_ok:
        daemon_detail = f"Daemon keeps exiting (last code {snap.last_exit_status})."

    checks: dict[str, CheckDetail] = {
        "daemon_process": CheckDetail(ok=daemon_ok, detail=daemon_detail),
        "ollama": ollama_check,
        "model": model_check,
        "telegram": telegram_check,
    }
    all_deps_ok = all(checks[k].ok for k in ("ollama", "model", "telegram"))

    if not snap.registered:
        state = MenuState.OFF
        summary = "Hearth daemon is off."
    elif not daemon_ok:
        state = MenuState.NEEDS_ATTENTION
        summary = daemon_detail
    elif not all_deps_ok:
        state = MenuState.NEEDS_ATTENTION
        failing = next(c for c in (ollama_check, model_check, telegram_check) if not c.ok)
        summary = failing.detail
    elif daemon_ok and all_deps_ok:
        state = MenuState.WORKING
        summary = "Hearth is working (hearth-nb)."
    else:
        state = MenuState.STARTING
        summary = "Daemon is starting."

    fix_action, fix_label = _pick_fix(checks, crash_loop=False)
    if state == MenuState.WORKING:
        fix_action, fix_label = FIX_NONE, ""

    doc = RuntimeStatusDocument(
        state=state,
        summary=summary,
        fix_action=fix_action,
        fix_label=fix_label,
        daemon_pid=snap.pid,
        daemon_runs=snap.runs,
        checks=checks,
    )
    doc.updated_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    return doc


def run_status() -> int:
    from hearth_nb.python_runtime import require_supported_python

    require_supported_python()
    try:
        doc = asyncio.run(build_menu_status())
    except ValueError as exc:
        # load_settings can still raise after build_menu_status starts a check.
        doc = _status_for_invalid_ollama_settings(read_launchd_snapshot(), exc)
    json.dump(doc.to_dict(), sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0 if doc.state.value in ("working", "starting") else 1