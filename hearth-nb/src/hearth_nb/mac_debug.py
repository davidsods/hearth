"""What the Mac app's development Debug panel shows: ``python -m hearth_nb mac-debug`` (HEA-510).

Read-only: databases are opened with ``mode=ro`` and nothing is created. Private text never gets this far. Each value is a
number, a time, or a word from a fixed list, so message bodies, event titles, account names and secrets have no way in.
Anything else is ``None``, which the app shows as "Unknown".
"""

from __future__ import annotations

import json
import platform
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from hearth_nb import __version__, mac_checks
from hearth_nb.secret_redaction import redact_secrets

DELIVERY = "mac-delivery.json"  # written by the app
_EVENTS = 200
_RUN = re.compile(r"[0-9a-f]{12}")
_NAME = re.compile(r"[A-Za-z0-9][\w.:/-]{0,79}")
_ERROR = re.compile(r"(?:\w+\.)*\w*(?:Error|Exception|Timeout|Exceeded)(?=:|$)")
_STEPS = {
    "source": {"read", "denied", "unavailable", "failed", "calendar_changed"},
    "decision": {"early", "nothing_early", "missed", "superseded"},
    "update": {"stored", "duplicate"},
    "chat": {"saved", "failed"},
    "notification": {"posted", "failed", "off", "not_allowed", "app_active", "service_stopped"},
}
_REASONS = {"chat_unreadable", "write_failed", "macos_refused"}


def _name(value: Any) -> str | None:
    """A model or tool name. Anything that isn't shaped like one, or looks like a secret, is unknown."""
    return value if isinstance(value, str) and _NAME.fullmatch(value) and redact_secrets(value) == value else None


def _number(value: Any) -> float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _time(value: Any) -> str | None:
    try:
        return f"{datetime.fromtimestamp(float(value), mac_checks.local_zone()):%Y-%m-%d %H:%M:%S}"
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _rows(path: Path, sql: str, args: tuple = ()) -> list[sqlite3.Row] | None:
    """None when the file or table can't be read, which is different from no rows."""
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(sql, args).fetchall()
    except (OSError, sqlite3.Error):
        return None


def _events(db: Path, data_dir: Path) -> list[dict]:
    """Every recorded step, oldest first: the service's own, then what the app did with the update."""
    raw = [dict(row) for row in _rows(db, "SELECT * FROM mac_check_runs ORDER BY at_s DESC, rowid DESC LIMIT ?", (_EVENTS,)) or []][::-1]
    try:
        app = json.loads((data_dir / DELIVERY).read_text())
        raw += [{**row, "at_s": row.get("at")} for row in app if isinstance(row, dict)] if isinstance(app, list) else []
    except (OSError, ValueError):
        pass
    events = []
    for row in raw:
        run, step, outcome, at = str(row.get("run")), str(row.get("step")), str(row.get("outcome")), _time(row.get("at_s"))
        if at and _RUN.fullmatch(run) and outcome in _STEPS.get(step, ()):
            reason, attempts = row.get("reason"), _number(row.get("attempts"))
            events.append({"chat": row.get("chat"), "at_s": float(row["at_s"]), "at": at, "run": run, "step": step, "outcome": outcome,
                           "attempts": int(attempts or 1), "reason": reason if isinstance(reason, str) and reason in _REASONS else None})
    return sorted(events, key=lambda e: e["at_s"])[-_EVENTS:]


def _runtime(db: Path, events: list[dict], now: datetime) -> dict:
    from hearth_nb.browser.install import chromium_installed
    from hearth_nb.status_cli import read_launchd_snapshot

    service, beat = read_launchd_snapshot(), _rows(db, "SELECT at_s FROM mac_check_beat")
    mode, schema = _rows(db, "PRAGMA journal_mode"), _rows(db, "SELECT max(version) AS v FROM hearth_schema_version")
    try:
        disk = f"{shutil.disk_usage(db.parent).free / 1e9:.1f} GB"
    except OSError:
        disk = None
    failures = [e for e in events if e["outcome"] in ("failed", "unavailable", "denied") and now.timestamp() - e["at_s"] < 86_400]
    home = str(Path.home())
    return {
        "Service version": __version__, "Platform": f"macOS {platform.mac_ver()[0]} · {platform.machine()}" if platform.mac_ver()[0] else platform.system(),
        "Launch state": "Registered" if service.registered else "Not registered", "Process": f"Running · PID {service.pid}" if service.pid else "Not running",
        "Last heartbeat": _time(beat[0]["at_s"]) if beat else None,
        "Restarts": max(service.runs - 1, 0) if service.runs is not None else None, "Last exit code": service.last_exit_status,
        "Recent errors": f"{len(failures)} in the last day" + (f" · last: {failures[-1]['step']} {failures[-1]['outcome']}" if failures else ""),
        "Storage location": "~" + str(db)[len(home):] if db.is_relative_to(home) else "Outside the home folder",
        "Storage health": f"Readable · schema {schema[0]['v']} · {mode[0][0]}" if schema and mode else None, "Disk available": disk,
        "Hearth browser": "installed" if chromium_installed() else "not installed",
    }


def _model(settings: Any) -> dict:
    traces = Path(settings.data_dir) / "traces.db"
    url = urlsplit(settings.ollama_base_url)
    call, tool, bad = (
        (_rows(traces, "SELECT started_at, duration_ms, status, json_extract(attrs, '$.input_tokens') AS i, json_extract(attrs, '$.output_tokens') AS o, "
               f"json_extract(attrs, '$.tool') AS tool, error FROM spans WHERE {where} ORDER BY started_at DESC LIMIT 1") or [None])[0]
        for where in ("kind='model'", "kind='tool'", "status='error' AND kind IN ('model','tool')"))
    tokens = [_number(call[key]) if call else None for key in ("i", "o")]
    kind = _ERROR.match(str(bad["error"])) if bad else None
    readable = _rows(traces, "SELECT 1 FROM spans LIMIT 1") is not None
    return {
        "Provider": "Ollama · on this Mac", "Endpoint": f"{url.hostname}:{url.port}" if url.port else url.hostname,
        "Model": _name(settings.ollama_model), "Context window": f"{settings.ollama_num_ctx} tokens" if _number(settings.ollama_num_ctx) else None,
        "Last call": _time(call["started_at"]) if call else None,
        "Last duration": f"{call['duration_ms'] / 1000:.1f} s" if call and _number(call["duration_ms"]) is not None else None,
        "Tokens in / out": f"{tokens[0]} / {tokens[1]}" if None not in tokens else None,
        "Last tool": f"{_name(tool['tool']) or 'Unknown tool'} · {'failed' if tool['status'] == 'error' else 'ok'}" if tool else None,
        "Last error": f"{kind[0] if kind else 'Type not recorded'} · {_time(bad['started_at'])}" if bad else "None recorded" if readable else None,
    }


def _access(db: Path) -> dict:
    from hearth_nb import connection_scopes

    if connection_scopes.enabled():
        folders = connection_scopes.selection("folders")
        scope = {"Calendar scope": "1 calendar" if connection_scopes.selection("calendar") else "None chosen",
                 "Mail scope": "1 mailbox" if connection_scopes.selection("email") else "None chosen",
                 "Files scope": f"{len(folders) if isinstance(folders, list) else 0} folders · {len(connection_scopes.folders())} available"}
    else:
        scope = dict.fromkeys(("Calendar scope", "Mail scope", "Files scope"), "Not limited in this build")
    pending = _rows(db, "SELECT 1 FROM approvals WHERE status='pending'")
    return scope | {"Pending approvals": None if pending is None else len(pending)}


def _check(check: mac_checks.Check, events: list[dict], now: datetime) -> dict:
    mine = [e for e in events if e["chat"] == check.chat and e["step"] in ("source", "decision", "update")]
    last = [e for e in mine if e["run"] == mine[-1]["run"]] if mine else []
    outcomes = [e["outcome"] for e in mine]
    result = next((e["outcome"] for e in reversed(last) if e["step"] != "update"), None)
    reads = sum(e["step"] == "source" for e in last)
    return {
        "Chat": f"chat-{check.chat[:8]}" if _NAME.fullmatch(check.chat) else None, "Check": "Early meeting", "State": {"proposed": "Waiting for approval", "on": "Enabled", "paused": "Paused"}[check.state],
        "Schedule": f"Daily at {check.at}", "Time zone": now.tzinfo.key, "Condition": f"First meeting next day starts before {check.before}",
        "Next run": f"{check.next_day} {check.at}" if check.state == "on" else "None",
        "Last run": last[-1]["at"] if last else "Never" if check.state == "proposed" else None, "Run ID": last[-1]["run"] if last else None,
        "Last result": result, "Retries in last run": max(reads - 1, 0) if last else None,
        "Missed runs": outcomes.count("missed"), "Duplicates stopped": outcomes.count("duplicate"),
    }


def _delivery(events: list[dict], updates: list | None) -> dict:
    stored = {e["run"] for e in events if e["step"] == "update" and e["outcome"] == "stored"}
    saved = {e["run"] for e in events if e["step"] == "chat" and e["outcome"] == "saved"}
    sent = [e for e in events if e["step"] == "update" and e["outcome"] == "stored"]
    run = sent[-1]["run"] if sent else None
    out: dict = {"Last update": sent[-1]["at"] if sent else "None yet" if updates is not None else None, "Run ID": run}
    for step, label in (("chat", "Chat write"), ("notification", "Notification")):
        last = next((e for e in reversed(events) if run and e["run"] == run and e["step"] == step), None)
        out |= {label: last["outcome"] if last else None, f"{label} retries": last["attempts"] - 1 if last else None,
                f"{label} failure": (last["reason"] or "Reason not recorded") if last and last["outcome"] == "failed" else "None" if last else None}
    return out | {"Backlog": f"{len(stored - saved)} not in chat yet" if updates is not None else None}


def report(settings: Any) -> dict:
    from hearth_nb.store.db import resolve_hearth_db_path

    db, now = resolve_hearth_db_path(settings.data_dir), datetime.fromtimestamp(mac_checks.clock(), mac_checks.local_zone())
    events = _events(db, Path(settings.data_dir))
    updates = _rows(db, "SELECT chat FROM mac_check_updates WHERE day NOT LIKE ?",
                    (mac_checks.REMINDER_DAY_PREFIX + "%",))
    checks = [mac_checks.Check(**json.loads(row["body"])) for row in _rows(db, "SELECT body FROM mac_checks ORDER BY chat") or []]
    return {
        "runtime": _runtime(db, events, now), "model": _model(settings), "access": _access(db),
        "checks": [_check(check, events, now) for check in checks], "delivery": _delivery(events, updates),
        "events": [{key: e[key] for key in ("at", "run", "step", "outcome", "attempts", "reason")} for e in events],
    }


def run_cli() -> str:
    from hearth_nb.app import load_settings

    return json.dumps(report(load_settings()))
