"""HEA-551: private stdin for header search. Never address Mail.app."""

import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from hearth_nb import connection_scopes
from hearth_nb.mail import runtime
from hearth_nb.mail.jxa import SEARCH_MAIL_STDIN_JXA

ROOT = Path(__file__).resolve().parents[2]
META = yaml.safe_load((ROOT / "evals/features/hea551-mail-input.yaml").read_text())["cases"][0]["metadata"]
SCOPE = META["selection"]
TERMS = dict(sender="ari@example.test", subject="itinerary", query="Cedar", since_hours=0, limit=3)


@pytest.fixture
def search(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    monkeypatch.setattr(runtime, "_TEST_BACKEND", runtime.OsascriptMailBackend())
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="darwin"))
    (tmp_path / "connection-scopes.json").write_text(json.dumps({"email": SCOPE}))

    def invoke(run, **terms):
        monkeypatch.setattr(runtime, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
        return runtime.search_mail(**{**TERMS, **terms})

    return invoke


@pytest.mark.parametrize("outcome", ["granted", "denied", "timeout", "malformed", "pipe_error"])
def test_query_and_scope_only_in_pipe(search, caplog, outcome):
    caplog.set_level(logging.DEBUG)
    query = 'Cedar "quoted" \\ 🗓\n); throw Error("private"); //'
    seen = []

    def run(argv, **options):
        assert argv == ["osascript", "-l", "JavaScript", "-e", SEARCH_MAIL_STDIN_JXA]
        assert options["shell"] is False and "env" not in options
        text = options.pop("input")
        assert json.loads(text) == {**TERMS, "query": query, "scoped": True, "scope": SCOPE}
        seen.append((argv, options))
        if outcome == "pipe_error":
            raise BrokenPipeError(text)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, options["timeout"], stderr=text)
        if outcome == "denied":
            return subprocess.CompletedProcess(argv, 1, "", "-1743 " + text)
        if outcome == "malformed":
            return subprocess.CompletedProcess(argv, 0, "broken " + text, "")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"messages": META["mail_eval_messages"]}), "")

    result = search(run, query=query)
    assert len(seen) == 1
    for marker in ("Cedar", TERMS["sender"], TERMS["subject"], SCOPE["account"], *SCOPE["path"]):
        assert marker not in str(seen) + caplog.text + (result.detail or "")
    if outcome == "granted":
        assert result.permission == "granted"
        assert [row.message_id for row in result.messages] == ["17"]
    else:
        assert not result.messages
        assert result.permission == ("denied" if outcome == "denied" else "unavailable")


def test_existing_unscoped_mode_still_uses_private_input(search, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    calls = []

    def run(argv, **options):
        assert argv == ["osascript", "-l", "JavaScript", "-e", SEARCH_MAIL_STDIN_JXA]
        calls.append(json.loads(options["input"]))
        return subprocess.CompletedProcess(argv, 0, '{"messages":[]}', "")

    assert search(run).permission == "granted"
    assert calls == [{**TERMS, "scoped": False}]


def test_bad_input_or_missing_scope_never_launches(search, tmp_path):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected subprocess")

    for bad in ("x" * 262145, "\ud800"):
        assert search(unexpected, query=bad).permission == "unavailable"
    (tmp_path / "connection-scopes.json").unlink()
    assert search(unexpected).detail == connection_scopes.MAIL_MISSING


def synthetic_script(replacement):
    binding = "Application('Mail')"
    assert SEARCH_MAIL_STDIN_JXA.count(binding) == 1
    script = SEARCH_MAIL_STDIN_JXA.replace(binding, replacement)
    assert "Application(" not in script
    return script


@pytest.mark.skipif(not shutil.which("node"), reason="Node required for synthetic validation")
def test_invalid_input_rejected_before_mail():
    script = synthetic_script("unexpectedAccess()") + """
    function readSearchInput() { return line; }
    function unexpectedAccess() { throw Error("unexpected Mail access"); }
    var line;
    for (line of JSON.parse(require('fs').readFileSync(0, 'utf8'))) {
      if (JSON.parse(run([])).error !== 'invalid_search_input') throw Error("accepted invalid input");
    }
    """
    invalid = ["", "{", "null", "[]", json.dumps(TERMS)]
    for fields in ({"scope": None}, {"scope": {}}, {"scope": {**SCOPE, "path": []}},
                   {"scoped": False}, {"query": 1}, {"raw_source": True}, {"limit": "3"}):
        invalid.append(json.dumps({**TERMS, "scoped": True, "scope": SCOPE, **fields}))
    subprocess.run(["node", "-e", script], input=json.dumps(invalid), text=True, timeout=10, check=True)


@pytest.mark.skipif(sys.platform != "darwin", reason="JXA stdin requires macOS")
def test_native_jxa_stdin_with_synthetic_mail(search):
    # Keep scope and search terms off the command line even in this fixture.
    script = synthetic_script("fakeMail(input)") + """
    function fakeMail(input) {
      if (input.scope.path[1].codePointAt(6) !== 0x1f4ec) throw Error("Unicode lost");
      function row(id, title) {
        return {id: () => id, sender: () => input.sender, subject: () => title,
                dateReceived: () => new Date(), readStatus: () => false,
                source: () => { throw Error("unexpected body read"); }};
      }
      function messages() { return [row(5, "other"), row(17, input.query + " " + input.subject)]; }
      messages.whose = () => messages;
      const box = {name: () => input.scope.path[1], messages};
      const parent = {name: () => input.scope.path[0], mailboxes: () => [box]};
      return {accounts: () => [{id: () => input.scope.account, enabled: () => true, mailboxes: () => [parent]}]};
    }
    """

    def run(argv, **kwargs):
        assert argv == ["osascript", "-l", "JavaScript", "-e", SEARCH_MAIL_STDIN_JXA]
        return subprocess.run(["/usr/bin/osascript", *argv[1:4], script], **kwargs)

    result = search(run)
    assert [(row.message_id, row.subject, row.read) for row in result.messages] == [("17", "Cedar itinerary", False)]
