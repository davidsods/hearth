"""Mail list and read keep mailbox names, scope ids and message ids off the command line."""

import json
import logging
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from hearth_nb import connection_scopes
from hearth_nb.mail import jxa, runtime

MAILBOX = "Boîte-Privée"
ACCOUNT = "acct-secret-9"
MESSAGE_ID = "MSG-SECRET-42"
MARKERS = (MAILBOX, ACCOUNT, MESSAGE_ID)
LISTING = json.dumps({"messages": [{"message_id": "7", "sender": "Ari", "subject": "Hi", "date": "d", "read": True}]})
MESSAGE = json.dumps({"message_id": MESSAGE_ID, "sender": "Ari", "subject": "Hi", "date": "d", "read": True, "body": "B"})


@pytest.fixture
def boundary(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="darwin"))
    calls = []
    reply = {"proc": None, "raise": None}

    def fake_run(args, **kwargs):
        calls.append((list(args), kwargs.get("input"), dict(kwargs.get("env") or os.environ), kwargs.get("timeout")))
        if reply["raise"]:
            raise reply["raise"]
        proc = reply["proc"]
        if proc.returncode:  # Diagnostics may echo the request.
            proc.stderr += kwargs.get("input") or ""
        return proc

    monkeypatch.setattr(subprocess, "run", fake_run)

    def scoped(on):
        monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1" if on else "0")
        if on:
            choice = {"account": ACCOUNT, "label": "L", "path": ["Parent", MAILBOX]}
            (tmp_path / "connection-scopes.json").write_text(json.dumps({"email": choice}))

    return calls, reply, scoped


def ok(stdout):
    return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def lookups():
    return {
        "list": lambda: runtime.OsascriptMailBackend().list_recent(limit=5, mailbox=MAILBOX, since_hours=0),
        "read": lambda: runtime.OsascriptMailBackend().read_message(message_id=MESSAGE_ID),
    }


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("tool", ["list", "read"])
def test_lookup_details_reach_the_subprocess_only_through_stdin(boundary, caplog, tool, scoped):
    calls, reply, scope = boundary
    scope(scoped)
    caplog.set_level(logging.DEBUG)
    reply["proc"] = ok(LISTING if tool == "list" else MESSAGE)
    result = lookups()[tool]()
    assert result.permission == "granted"
    assert result.messages[0].message_id == ("7" if tool == "list" else MESSAGE_ID)
    argv, stdin, env, timeout = calls[0]
    assert len(argv) == 5 and argv[4] in (jxa.LIST_RECENT_JXA, jxa.READ_MESSAGE_JXA)
    sent = json.loads(stdin)
    assert sent["scoped"] is scoped
    assert (MAILBOX if tool == "list" else MESSAGE_ID) in stdin
    assert ("scope" in sent) is scoped
    assert timeout == runtime.OsascriptMailBackend._TIMEOUT
    for marker in MARKERS:
        assert marker not in " ".join(argv)
        assert all(marker not in k and marker not in v for k, v in env.items())
        assert marker not in caplog.text


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("tool", ["list", "read"])
def test_failed_lookup_surfaces_no_echoed_details(boundary, caplog, tool, scoped):
    calls, reply, scope = boundary
    scope(scoped)
    caplog.set_level(logging.DEBUG)
    for proc in (SimpleNamespace(returncode=1, stdout="", stderr="boom "), ok(json.dumps({"error": "mail_unavailable", "detail": MAILBOX}))):
        reply["proc"] = proc
        result = lookups()[tool]()
        assert not result.messages and result.permission != "granted"
        assert not any(marker in result.detail + caplog.text for marker in MARKERS)
    reply["raise"] = subprocess.TimeoutExpired(["osascript"], 45)
    timed_out = lookups()[tool]()
    assert timed_out.permission == "unavailable" and timed_out.detail == runtime._MSG_UNAVAILABLE
    assert not any(marker in caplog.text for marker in MARKERS)


@pytest.mark.parametrize("extra_bytes", [0, 1])
def test_lookup_enforces_utf8_byte_limit_before_launch(boundary, extra_bytes):
    calls, reply, scope = boundary
    scope(False)
    reply["proc"] = ok(MESSAGE)
    limit = 256 * 1024
    overhead = len(json.dumps({"message_id": "", "scoped": False}).encode("utf-8"))
    multibyte_chars, ascii_chars = divmod(limit + extra_bytes - overhead, 2)
    message_id = "é" * multibyte_chars + "x" * ascii_chars
    request = json.dumps({"message_id": message_id, "scoped": False}, ensure_ascii=False)
    assert len(request.encode("utf-8")) == limit + extra_bytes
    assert len(request) < limit

    result = runtime.OsascriptMailBackend().read_message(message_id=message_id)

    if extra_bytes:
        assert result.permission == "unavailable"
        assert not calls
    else:
        assert result.permission == "granted"
        assert len(calls) == 1
        assert calls[0][1] == request


def test_lookup_outside_the_selected_mailbox_never_launches(boundary):
    calls, reply, scope = boundary
    scope(True)
    result = runtime.OsascriptMailBackend().list_recent(limit=5, mailbox="Elsewhere", since_hours=0)
    assert result.permission == "denied" and "outside" in result.detail and not calls
    reply["proc"] = ok(json.dumps({"error": "message_not_found"}))
    missing = runtime.OsascriptMailBackend().read_message(message_id=MESSAGE_ID)
    assert missing.permission == "denied" and "selected" in missing.detail
    assert connection_scopes.enabled()


@pytest.mark.parametrize("script", [jxa.LIST_RECENT_JXA, jxa.READ_MESSAGE_JXA], ids=["list", "read"])
@pytest.mark.parametrize("request_json", [
    {"scoped": True, "message_id": "1", "mailbox": "m", "limit": 1},
    {"scoped": True, "scope": {"account": "a", "path": []}, "message_id": "1", "mailbox": "m"},
    {"scoped": False, "scope": {"account": "a", "path": ["p"]}, "message_id": "1", "mailbox": "m"},
    {"message_id": "1", "mailbox": "m"},
])
def test_script_rejects_a_damaged_scope_before_touching_mail(script, request_json):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to execute the static JXA script")  # reason: JXA runs under node here
    program = script + """
function Application() { throw new Error('Mail touched'); }
function readStdinInput() { return JSON.parse(require('fs').readFileSync(0, 'utf8')); }
console.log(run([]));"""
    proc = subprocess.run([node, "-e", program], input=json.dumps(request_json), capture_output=True, text=True, timeout=30)
    assert json.loads(proc.stdout) == {"error": "invalid_input"}


@pytest.mark.parametrize("script", [jxa.LIST_RECENT_JXA, jxa.READ_MESSAGE_JXA], ids=["list", "read"])
def test_script_rejects_argv_input_before_touching_mail(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to execute the static JXA script")  # reason: JXA runs under node here
    argv_request = json.dumps({"scoped": False, "message_id": "1", "mailbox": "m"})
    program = script + "\nfunction Application() { throw new Error('Mail touched'); }\n"
    program += "console.log(run([" + json.dumps(argv_request) + "]));"
    proc = subprocess.run([node, "-e", program], capture_output=True, text=True, timeout=30)
    assert json.loads(proc.stdout) == {"error": "invalid_input"}


def test_raw_source_reads_keep_their_own_argv_script(boundary):
    calls, reply, scope = boundary
    scope(False)
    reply["proc"] = ok(json.dumps({"messages": []}))
    runtime.OsascriptMailBackend().list_recent_source(limit=2, since_hours=3)
    argv, stdin, _env, timeout = calls[0]
    assert argv[4] is jxa.LIST_RECENT_SOURCE_JXA and stdin is None
    assert json.loads(argv[5])["raw_source"] is True and timeout == 5
    assert jxa.LIST_RECENT_SOURCE_JXA not in jxa.STDIN_JXA_SCRIPTS
