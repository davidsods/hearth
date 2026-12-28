"""HEA-510: the read-only report behind the Mac Debug panel (synthetic state only)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_nb import calendar_read, mac_checks as mc, mac_debug, status_cli
from hearth_nb.app import load_settings
from hearth_nb.browser import install
from hearth_nb.store.db import drop_hearth_db_handle, get_hearth_db, resolve_hearth_db_path
from hearth_nb.tracing import TraceStore

from test_hea509_mac_checks import Mac

BODY, DOCUMENT, CREDENTIAL, TOKEN = "MARKBODY", "MARKDOCUMENT", "MARKCREDENTIAL", "99887766:MARKTOKENmarktokenmarktoken"
MARKERS = (BODY, DOCUMENT, CREDENTIAL, "MARKTOKEN")
RUN = mc.run_id("a", "2030-01-07")


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name, value in {"HEARTH_DATA_DIR": str(tmp_path), "HEARTH_NB_CONNECTION_SCOPES": "1", "HEARTH_NB_MAC_CHECKS_ENABLED": "1",
                        "HEARTH_OLLAMA_BASE_URL": f"http://user:{CREDENTIAL}@127.0.0.1:11434/v1", "HEARTH_OLLAMA_MODEL": "synthetic:model"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setattr(status_cli, "read_launchd_snapshot", lambda: status_cli.LaunchdSnapshot(True, 4812, 3, 1))
    monkeypatch.setattr(install, "chromium_installed", lambda: False)
    yield Mac(tmp_path, monkeypatch)
    calendar_read.set_calendar_backend_for_tests(None)
    drop_hearth_db_handle(resolve_hearth_db_path(tmp_path))


def report() -> dict:
    return mac_debug.report(load_settings())


def deliver(mac: Mac, *rows: dict) -> None:
    (mac.dir / mac_debug.DELIVERY).write_text(json.dumps(list(rows)))


def step(name: str, outcome: str, when: str = "2030-01-07T19:01:05", **more) -> dict:
    return {"run": RUN, "step": name, "outcome": outcome, "at": datetime.fromisoformat(when).replace(tzinfo=mc.local_zone()).timestamp(), "attempts": 1} | more


def test_one_run_is_traced_from_the_calendar_to_the_notification(mac):
    mac.turn_on()
    mac.meetings(("Standup", "2030-01-08T08:30"))
    mac.tick("2030-01-07T19:01")
    deliver(mac, step("chat", "saved"), step("notification", "posted", "2030-01-07T19:01:06"))
    shown = report()
    assert [(e["run"], e["step"], e["outcome"]) for e in shown["events"]] == [
        (RUN, *pair) for pair in (("source", "read"), ("decision", "early"), ("update", "stored"), ("chat", "saved"), ("notification", "posted"))]
    assert [e["at"] for e in shown["events"]] == sorted(e["at"] for e in shown["events"])
    assert mac.shown()["updates"][0]["run"] == RUN
    [check] = shown["checks"]
    assert check | {"Run ID": RUN, "Last result": "early", "Retries in last run": 0, "Next run": "2030-01-08 19:00", "State": "Enabled",
                    "Schedule": "Daily at 19:00", "Time zone": "America/New_York", "Condition": "First meeting next day starts before 09:00"} == check
    assert shown["delivery"]["Backlog"] == "0 not in chat yet"


@pytest.mark.parametrize(("chat", "notification", "expected"), [
    (step("chat", "saved"), step("notification", "failed", attempts=3, reason="macos_refused"),
     {"Chat write": "saved", "Chat write failure": "None", "Notification": "failed", "Notification retries": 2, "Notification failure": "macos_refused"}),
    (step("chat", "failed", attempts=4, reason="write_failed"), step("notification", "posted"),
     {"Chat write": "failed", "Chat write retries": 3, "Chat write failure": "write_failed", "Notification": "posted", "Backlog": "1 not in chat yet"}),
])
def test_chat_and_notification_are_separate_outcomes(mac, chat, notification, expected):
    mac.turn_on()
    mac.meetings(("Standup", "2030-01-08T08:30"))
    mac.tick("2030-01-07T19:01")
    deliver(mac, chat, notification)
    shown = report()["delivery"]
    assert shown | expected == shown


def test_retries_missed_runs_and_a_change_during_the_look(mac, monkeypatch):
    mac.turn_on()
    mac.meetings(permission="denied")
    mac.tick("2030-01-07T19:01")
    mac.tick("2030-01-07T19:07")
    mac.meetings()
    mac.tick("2030-01-07T19:13")
    shown = report()
    assert [(e["step"], e["outcome"]) for e in shown["events"]] == [("source", "denied"), ("source", "denied"), ("source", "read"), ("decision", "nothing_early")]
    assert shown["checks"][0]["Retries in last run"] == 2 and shown["runtime"]["Recent errors"] == "2 in the last day · last: source denied"
    mac.tick("2030-01-10T09:00")
    assert report()["checks"][0] | {"Missed runs": 1, "Last result": "missed"} == report()["checks"][0]
    look = mc._look

    def paused_meanwhile(check, now):
        mac.do("pause")
        return look(check, now)

    monkeypatch.setattr(mc, "_look", paused_meanwhile)
    mac.meetings(("Standup", "2030-01-11T08:30"))
    assert mac.tick("2030-01-10T19:01") == []
    assert [e["outcome"] for e in report()["events"]][-2:] == ["read", "superseded"]


def test_private_text_never_reaches_the_report(mac):
    """Markers in every place the report reads from, or could read from by mistake."""
    mac.choose("cal-1", f"{BODY} calendar")
    mac.turn_on()
    mac.meetings((f"{BODY} standup", "2030-01-08T08:30"))
    mac.tick("2030-01-07T19:01")
    scopes = {"calendar": {"id": CREDENTIAL, "label": BODY}, "email": {"account": CREDENTIAL, "label": BODY, "path": [DOCUMENT]}, "folders": [{"path": f"/{DOCUMENT}"}]}
    (mac.dir / "connection-scopes.json").write_text(json.dumps(scopes))
    (mac.dir / "first-chat.json").write_text(BODY)
    deliver(mac, step("chat", "failed", reason=BODY), step(TOKEN, "saved"), step("chat", DOCUMENT), step("chat", "saved", run=CREDENTIAL),
            step("notification", "posted", at=TOKEN), step("notification", "failed", attempts=TOKEN))
    db = get_hearth_db(mac.dir)
    with db.lock, db.conn as conn:
        conn.execute("INSERT INTO mac_check_runs VALUES (?,?,?,?,?)", (TOKEN, BODY, mac.now, DOCUMENT, CREDENTIAL))
        conn.execute("INSERT INTO mac_check_runs VALUES (?,?,?,?,?)", (RUN, "a", mac.now, "source", BODY))
    store = TraceStore(mac.dir / "traces.db")
    row = {"trace_id": "t", "span_id": "s", "parent_span_id": None, "name": BODY, "started_at": mac.now, "duration_ms": 1200.0}
    store.insert_span(row | {"kind": "model", "status": "ok", "error": None, "attrs": {"input_tokens": 468, "output_tokens": 37, "output_messages": BODY}})
    store.insert_span(row | {"kind": "tool", "status": "error", "error": f"ValueError: {DOCUMENT} password={CREDENTIAL}", "attrs": {"tool": TOKEN, "result": DOCUMENT}})
    store.close()
    shown = report()
    assert not [m for m in MARKERS if m in json.dumps(shown)]
    model = shown["model"]
    assert model | {"Endpoint": "127.0.0.1:11434", "Model": "synthetic:model", "Last duration": "1.2 s", "Tokens in / out": "468 / 37",
                    "Last tool": "Unknown tool · failed"} == model
    assert model["Last error"].startswith("ValueError · ")
    assert shown["access"] == {"Calendar scope": "1 calendar", "Mail scope": "1 mailbox", "Files scope": "1 folders · 0 available", "Pending approvals": 0}


@pytest.mark.parametrize("error", [f"{BODY}: failed", f"{BODY}", f"boom {CREDENTIAL}Error"])
def test_an_error_without_a_plain_type_is_not_repeated(mac, error):
    store = TraceStore(mac.dir / "traces.db")
    store.insert_span({"trace_id": "t", "span_id": "s", "parent_span_id": None, "name": "n", "kind": "model", "started_at": 1.0, "duration_ms": 1.0,
                       "status": "error", "error": error, "attrs": {}})
    store.close()
    assert report()["model"]["Last error"].startswith("Type not recorded · ")


def test_unknown_values_are_none_and_nothing_is_created(mac):
    before = sorted(p.name for p in mac.dir.rglob("*"))
    shown = report()
    assert shown["checks"] == shown["events"] == []
    for section, keys in {"runtime": ("Last heartbeat", "Storage health"), "model": ("Last call", "Last duration", "Tokens in / out", "Last tool", "Last error"),
                          "access": ("Pending approvals",), "delivery": ("Last update", "Chat write", "Notification", "Backlog")}.items():
        assert all(shown[section][key] is None for key in keys), section
    assert shown["runtime"] | {"Process": "Running · PID 4812", "Restarts": 2, "Last exit code": 1} == shown["runtime"]
    assert sorted(p.name for p in mac.dir.rglob("*")) == before


def test_reading_twice_changes_no_data(mac, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=20_000_000_000))
    mac.turn_on()
    mac.meetings(("Standup", "2030-01-08T08:30"))
    mac.tick("2030-01-07T19:01")
    deliver(mac, step("chat", "saved"))
    db = resolve_hearth_db_path(mac.dir)

    def state():
        with sqlite3.connect(db) as conn:
            return list(conn.iterdump()), {p.name: p.read_bytes() for p in mac.dir.glob("*.json")}

    before = state()
    assert report() == report()
    assert state() == before
    assert report()["runtime"]["Last heartbeat"] == "2030-01-07 19:01:00"


def test_command_prints_one_json_line(tmp_path):
    command = (
        "import runpy\n"
        "from hearth_nb.browser import install\n"
        "install.chromium_installed = lambda: False\n"
        "runpy.run_module('hearth_nb', run_name='__main__', alter_sys=True)\n"
    )
    result = subprocess.run([sys.executable, "-c", command, "mac-debug"], capture_output=True, text=True, timeout=60, check=True, env={
        "PATH": "/usr/bin:/bin", "PYTHONPATH": ":".join(sys.path), "HEARTH_DATA_DIR": str(tmp_path), "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9/v1",
        "HEARTH_OLLAMA_MODEL": "synthetic:model", "HEARTH_LAUNCH_AGENT_LABEL": "com.hearth.synthetic-test"})
    shown = json.loads(result.stdout.splitlines()[-1])
    assert set(shown) == {"runtime", "model", "access", "checks", "delivery", "events"}
    assert shown["runtime"]["Process"] == "Not running" and not list(tmp_path.iterdir())
