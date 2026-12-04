"""Runtime status file, launchd crash-loop heuristics, and menu-bar aggregation."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import httpx

from hearth_daemon.config import Settings
from hearth_daemon.ollama_client import OllamaUnavailableError, _ollama_root, check_ollama
from hearth_daemon.secret_redaction import redact_secrets

logger = logging.getLogger(__name__)

RUNTIME_STATUS_FILENAME = "runtime-status.json"
STARTUP_EVENTS_FILENAME = "startup-events.json"
LAUNCHD_HISTORY_FILENAME = "launchd-snapshot-history.json"

CRASH_LOOP_WINDOW_SECONDS = 120
CRASH_LOOP_MIN_RUN_DELTA = 3
CRASH_LOOP_MIN_STARTS = 5
HEARTBEAT_STALE_SECONDS = 90
STARTING_GRACE_SECONDS = 45

FIX_NONE = "none"
FIX_START_OLLAMA = "start_ollama"
FIX_RESTART_DAEMON = "restart_daemon"
FIX_OPEN_LOGS = "open_logs"
FIX_SETUP_WIZARD = "setup_wizard"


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
        payload: dict[str, Any] = {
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
        return payload


def runtime_status_path(data_dir: Path) -> Path:
    return Path(data_dir) / RUNTIME_STATUS_FILENAME


def read_runtime_status_file(data_dir: Path) -> dict[str, Any] | None:
    path = runtime_status_path(data_dir)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def write_runtime_status(data_dir: Path, document: RuntimeStatusDocument) -> Path:
    path = runtime_status_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    document.updated_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    path.write_text(json.dumps(document.to_dict(), indent=2) + "\n", encoding="utf-8")
    return path


def record_startup_event(data_dir: Path) -> list[float]:
    """Append a startup timestamp (epoch seconds) and return recent window."""
    path = Path(data_dir) / STARTUP_EVENTS_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    events: list[float] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                events = [float(x) for x in raw]
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            events = []
    events.append(now)
    cutoff = now - CRASH_LOOP_WINDOW_SECONDS
    events = [t for t in events if t >= cutoff]
    path.write_text(json.dumps(events) + "\n", encoding="utf-8")
    return events


def rapid_restart_count(events: list[float]) -> int:
    return len(events)


def should_enter_backoff(events: list[float]) -> bool:
    return rapid_restart_count(events) >= CRASH_LOOP_MIN_STARTS


def read_launchd_snapshot(label: str = "com.hearth.daemon") -> LaunchdSnapshot:
    if sys.platform != "darwin":
        return LaunchdSnapshot()
    service = f"gui/{__import__('os').getuid()}/{label}"
    try:
        proc = subprocess.run(
            ["/bin/launchctl", "print", service],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return LaunchdSnapshot(registered=False)
    pid: int | None = None
    runs: int | None = None
    last_exit: int | None = None
    for line in proc.stdout.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("pid = "):
            raw = trimmed.removeprefix("pid = ")
            if raw != "-" and raw.isdigit():
                value = int(raw)
                if value > 0:
                    pid = value
        elif trimmed.startswith("runs = "):
            raw = trimmed.removeprefix("runs = ")
            if raw.isdigit():
                runs = int(raw)
        elif trimmed.startswith("last exit status = "):
            raw = trimmed.removeprefix("last exit status = ")
            if raw.lstrip("-").isdigit():
                last_exit = int(raw)
    return LaunchdSnapshot(registered=True, pid=pid, runs=runs, last_exit_status=last_exit)


def _append_launchd_history(data_dir: Path, snap: LaunchdSnapshot) -> list[dict[str, Any]]:
    path = Path(data_dir) / LAUNCHD_HISTORY_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    history: list[dict[str, Any]] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                history = [h for h in raw if isinstance(h, dict)]
        except (OSError, json.JSONDecodeError):
            history = []
    now = time.time()
    history.append(
        {
            "t": now,
            "runs": snap.runs,
            "pid": snap.pid,
            "last_exit_status": snap.last_exit_status,
        }
    )
    cutoff = now - CRASH_LOOP_WINDOW_SECONDS
    history = [h for h in history if float(h.get("t", 0)) >= cutoff]
    path.write_text(json.dumps(history) + "\n", encoding="utf-8")
    return history


def detect_crash_loop_from_history(history: list[dict[str, Any]]) -> bool:
    runs_samples = [int(h["runs"]) for h in history if h.get("runs") is not None]
    if len(runs_samples) < 2:
        return False
    delta = max(runs_samples) - min(runs_samples)
    if delta >= CRASH_LOOP_MIN_RUN_DELTA:
        return True
    pids = [h.get("pid") for h in history]
    live = sum(1 for p in pids if isinstance(p, int) and p > 0)
    return live == 0 and len(history) >= 4


async def check_telegram_getme(settings: Settings) -> CheckDetail:
    if not settings.channel_telegram_enabled:
        return CheckDetail(ok=True, detail="Telegram channel disabled.")
    token = (settings.telegram_bot_token or "").strip()
    if not token:
        return CheckDetail(
            ok=False,
            detail="Telegram bot token is not set. Paste it in the Hearth setup wizard.",
        )
    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(url)
            payload = response.json()
    except httpx.HTTPError as exc:
        return CheckDetail(
            ok=False,
            detail=redact_secrets(f"Could not reach Telegram to verify the bot ({exc})."),
        )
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


async def check_ollama_tags(settings: Settings) -> tuple[CheckDetail, CheckDetail]:
    """Return (reachability, model_present) checks."""
    try:
        await check_ollama(settings)
    except OllamaUnavailableError as exc:
        msg = redact_secrets(str(exc))
        return (
            CheckDetail(ok=False, detail=msg),
            CheckDetail(ok=False, detail=f"Cannot check model — {msg}"),
        )
    root = _ollama_root(settings.ollama_base_url)
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{root}/api/tags")
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPError as exc:
        detail = redact_secrets(f"Ollama reachable but /api/tags failed ({exc}).")
        return (
            CheckDetail(ok=True, detail="Ollama is running."),
            CheckDetail(ok=False, detail=detail),
        )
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


def last_assistant_reply_at(db_path: Path) -> str | None:
    if not db_path.is_file():
        return None
    try:
        import sqlite3

        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT created_at FROM thread_messages "
                "WHERE role = 'assistant' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        if row and row[0]:
            return str(row[0])
    except sqlite3.Error:
        return None
    return None


def _heartbeat_fresh(saved: dict[str, Any] | None) -> bool:
    if not saved:
        return False
    updated = saved.get("updated_at")
    heartbeat = saved.get("heartbeat_at") or updated
    if not isinstance(heartbeat, str):
        return False
    try:
        seen = datetime.fromisoformat(heartbeat.replace("Z", "+00:00"))
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - seen).total_seconds()
        return age <= HEARTBEAT_STALE_SECONDS
    except ValueError:
        return False


def _pick_fix(checks: dict[str, CheckDetail], *, crash_loop: bool) -> tuple[str, str]:
    if crash_loop:
        return FIX_OPEN_LOGS, "Open logs"
    if not checks.get("ollama", CheckDetail(ok=True, detail="")).ok:
        return FIX_START_OLLAMA, "Start Ollama"
    if not checks.get("model", CheckDetail(ok=True, detail="")).ok:
        return FIX_NONE, ""
    if not checks.get("telegram", CheckDetail(ok=True, detail="")).ok:
        return FIX_SETUP_WIZARD, "Open setup wizard"
    if not checks.get("daemon_process", CheckDetail(ok=True, detail="")).ok:
        return FIX_RESTART_DAEMON, "Restart daemon"
    return FIX_NONE, ""


async def build_menu_status(
    settings: Settings,
    *,
    snapshot: LaunchdSnapshot | None = None,
) -> RuntimeStatusDocument:
    """Aggregate checks into a single menu-bar state."""
    snap = snapshot or read_launchd_snapshot()
    history = _append_launchd_history(settings.data_dir, snap)
    saved = read_runtime_status_file(settings.data_dir)
    events = []
    events_path = Path(settings.data_dir) / STARTUP_EVENTS_FILENAME
    if events_path.is_file():
        try:
            raw = json.loads(events_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                events = [float(x) for x in raw]
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            events = []

    crash_loop = (
        detect_crash_loop_from_history(history)
        or rapid_restart_count(events) >= CRASH_LOOP_MIN_STARTS
        or bool(saved and saved.get("crash_loop"))
    )
    backoff_active = bool(saved and saved.get("backoff_active"))

    ollama_check, model_check = await check_ollama_tags(settings)
    telegram_check = await check_telegram_getme(settings)
    last_reply = last_assistant_reply_at(settings.sqlite_path())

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
    if isinstance(saved, dict) and saved.get("model_preload_ok") is False:
        preload_detail = str(
            saved.get("model_preload_detail") or "Model preload failed at startup."
        )
        checks["model_preload"] = CheckDetail(ok=False, detail=preload_detail)
    if last_reply:
        checks["last_reply"] = CheckDetail(ok=True, detail=f"Last reply at {last_reply}.")
    else:
        checks["last_reply"] = CheckDetail(
            ok=True,
            detail="No assistant replies in memory yet.",
        )

    all_deps_ok = all(
        checks[k].ok for k in ("ollama", "model", "telegram") if k in checks
    )
    heartbeat = _heartbeat_fresh(saved)

    if not snap.registered:
        state = MenuState.OFF
        summary = "Hearth daemon is off."
    elif backoff_active or crash_loop:
        state = MenuState.NEEDS_ATTENTION
        summary = (
            saved.get("summary")
            if isinstance(saved, dict) and saved.get("summary")
            else "The daemon is crash-looping and paused itself. Open logs for details."
        )
    elif not daemon_ok:
        state = MenuState.NEEDS_ATTENTION
        summary = daemon_detail
    elif daemon_ok and not all_deps_ok:
        state = MenuState.NEEDS_ATTENTION
        failing = next(c for c in (ollama_check, model_check, telegram_check) if not c.ok)
        summary = failing.detail
    elif daemon_ok and all_deps_ok and not heartbeat:
        state = MenuState.STARTING
        summary = "Daemon is starting — waiting for a stable heartbeat."
    elif daemon_ok and all_deps_ok and heartbeat:
        state = MenuState.WORKING
        summary = "Hearth is working."
    else:
        state = MenuState.STARTING
        summary = "Daemon is starting."

    fix_action, fix_label = _pick_fix(checks, crash_loop=crash_loop or backoff_active)
    if state == MenuState.WORKING:
        fix_action, fix_label = FIX_NONE, ""

    return RuntimeStatusDocument(
        state=state,
        summary=summary,
        fix_action=fix_action,
        fix_label=fix_label,
        crash_loop=crash_loop,
        backoff_active=backoff_active,
        daemon_pid=snap.pid,
        daemon_runs=snap.runs,
        checks=checks,
        last_assistant_reply_at=last_reply,
    )


def write_working_heartbeat(data_dir: Path, *, extra: dict[str, Any] | None = None) -> None:
    """Daemon calls this periodically while healthy."""
    path = runtime_status_path(data_dir)
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    payload: dict[str, Any] = {
        "state": MenuState.WORKING.value,
        "summary": "Hearth is working.",
        "fix_action": FIX_NONE,
        "fix_label": "",
        "crash_loop": False,
        "backoff_active": False,
        "heartbeat_at": now,
        "updated_at": now,
    }
    if extra:
        payload.update(extra)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def write_failure_status(data_dir: Path, summary: str, *, crash_loop: bool = False) -> None:
    doc = RuntimeStatusDocument(
        state=MenuState.NEEDS_ATTENTION,
        summary=redact_secrets(summary),
        fix_action=FIX_OPEN_LOGS if crash_loop else FIX_NONE,
        fix_label="Open logs" if crash_loop else "",
        crash_loop=crash_loop,
        backoff_active=False,
    )
    write_runtime_status(data_dir, doc)