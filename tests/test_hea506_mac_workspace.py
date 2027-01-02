"""Exercise HEA-506 with isolated storage, a synthetic reply, and no daemon."""

import json
import os
import plistlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

import pytest
import yaml

from test_hea770_delete_confirmation import check_delete_confirmation
from test_hea825_activity_recovery import check_activity_unavailable_reason

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "HearthApp"
PROJECT = APP / "Hearth.xcodeproj"
DATASET = ROOT / "evals/features/hea506-salt-cobalt-mac-workspace.yaml"
HEA837_DATASET = ROOT / "evals/features/hea837-native-mac-chat-verification.yaml"
requires_swift = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required",
)


def build_workspace(driver, binary, modules, *, timeout=180):
    project_file = PROJECT / "project.pbxproj"
    source_phases = project_file.read_text().split("/* Begin PBXSourcesBuildPhase section */")[1]
    source_names = set(source_phases.split("/* End PBXSourcesBuildPhase section */")[0].split())
    subprocess.run([
        "swiftc", "-swift-version", "5", "-D", "DEBUG", "-whole-module-optimization",
        "-module-cache-path", str(modules), "-o", str(binary),
        str(driver),
        *(str(path) for path in sorted((APP / "Hearth").glob("*.swift"))
          if path.name in source_names and path.name != "HearthApp.swift"),
    ], check=True, timeout=timeout)


@pytest.fixture(scope="module")
def workspace_guards(tmp_path_factory):
    return stage_workspace_guards(tmp_path_factory.mktemp("workspace-guards"))


@pytest.fixture(scope="module")
def workspace_host(tmp_path_factory, workspace_guards):
    tmp_path = tmp_path_factory.mktemp("workspace-host")
    app = tmp_path / "HearthWorkspaceFixture.app"
    binary = app / "Contents/MacOS/HearthWorkspaceFixture"
    binary.parent.mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": f"com.hearth.workspace.fixture.{uuid.uuid4().hex}",
        "CFBundleExecutable": binary.name,
        "CFBundleName": "Hearth Workspace Fixture",
        "CFBundlePackageType": "APPL",
    }))
    driver = tmp_path / "WorkspaceChecks.swift"
    source = (APP / "Verification/WorkspaceChecks.swift").read_text()
    # HEA-787 replaced the stopped-engine message that the Connect offer driver expects.
    source = source.replace(
        'sources.union(["Access controls unavailable"])',
        'sources.union(["Hearth’s engine isn’t running.", "Retry"])',
    )
    # AppKit window creation must stay on the main thread during the icon render.
    appkit_modes = 'if ["reopen", "connect-offer",'
    assert source.count(appkit_modes) == 1
    driver.write_text(source.replace(appkit_modes, 'if ["sidebar-icon", "reopen", "connect-offer",'))
    # Focused Mac runs build this driver with a fresh Swift module cache.
    build_workspace(driver, binary, tmp_path / "modules", timeout=300)
    return app, binary, workspace_guards


def stage_workspace_guards(tmp_path):
    project_file = PROJECT / "project.pbxproj"
    guards = tmp_path / "chat-guards"
    guard_phase = json.loads(subprocess.check_output(
        ["plutil", "-extract", "objects.E10000000000000000000083", "json", "-o", "-", str(project_file)],
        text=True,
    ))
    env = dict(os.environ, SCRIPT_OUTPUT_FILE_0=str(guards))
    for index, path in enumerate(guard_phase["inputPaths"]):
        env[f"SCRIPT_INPUT_FILE_{index}"] = path.replace("$(SRCROOT)", str(APP))
    subprocess.run([guard_phase["shellPath"], "-c", guard_phase["shellScript"]], env=env, check=True, timeout=15)
    # Keep the staged guards ahead of any hearth_nb package installed in the test venv.
    (guards / "hearth_nb/__init__.py").touch()
    return guards


@pytest.fixture
def workspace_fixture(tmp_path):
    metadata = yaml.safe_load(DATASET.read_text())["cases"][0]["metadata"]
    data = {
        "messages": metadata["workspace_messages"],
        "history": metadata["workspace_v3_history"],
        "replyPrefix": metadata["workspace_reply_prefix"],
    }
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps(data))
    history = tmp_path / "history"
    history.mkdir()
    (history / "local-chat-v3.json").write_text(json.dumps(data["history"]))
    return fixture, history


@requires_swift
@pytest.mark.timeout(570)  # The first case builds both Swift drivers.
@pytest.mark.parametrize("has_legacy", [True, False], ids=["upgrade", "fresh"])
def test_workspace_reopens_separate_v3_chats_and_matches_palette(
    workspace_host, workspace_fixture, app_lock_driver, has_legacy,
):
    _, binary, guards = workspace_host
    fixture, history = workspace_fixture
    legacy = history / "local-chat-v3.json"
    preview = history / "local-chat-v2.json"
    before = legacy.read_bytes() if has_legacy else None
    if has_legacy:
        preview.write_text(json.dumps([{"role": "user", "content": "Bearer synthetic-preview-credential"}]))
    else:
        legacy.unlink()
        fixture.write_text(json.dumps(dict(json.loads(fixture.read_text()), history=[])))
    subprocess.run(
        [str(binary), "seed", str(fixture), str(history), str(guards), sys.executable],
        check=True, timeout=25,
    )
    assert not preview.exists()
    executable = copy_app_lock_driver(app_lock_driver, history.parent)
    run_app_lock_driver(executable, history.parent, "reopen", history, fixture)
    assert not preview.exists()
    assert (legacy.read_bytes() if legacy.exists() else None) == before


@requires_swift
@pytest.mark.timeout(240)  # Allow the shared Swift build, guard staging, and recovery journey.
def test_hea550_retry_only_clears_the_original_draft_after_success(workspace_host, tmp_path):
    _, binary, guards = workspace_host
    dataset = ROOT / "evals/features/hea550-mac-chat-recovery.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    fixture = tmp_path / "recovery.json"
    fixture.write_text(json.dumps({
        "messages": [case["inputs"]["prompt"], case["metadata"]["other_chat"]],
        "replyPrefix": case["metadata"]["mock_reply"],
        "history": [],
    }))
    subprocess.run([
        str(binary), "recovery", str(fixture), str(tmp_path / "profile"), str(guards), sys.executable,
    ], check=True, timeout=30, env={"HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path),
                                   "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin"})


@requires_swift
@pytest.mark.timeout(240)  # Allow the shared Swift build and the native journey.
def test_hea695_workspace_reply_stays_in_originating_chat(workspace_host, tmp_path):
    _, binary, guards = workspace_host
    case = yaml.safe_load((ROOT / "evals/features/hea695-mac-chat-workspace-wiring.yaml").read_text())["cases"][0]
    fixture = tmp_path / "one-turn.json"
    fixture.write_text(json.dumps({
        **case["metadata"]["workspace"],
        "prompt": case["inputs"]["prompt"],
        "preview": case["evaluators"][1]["HearthBehaviorCheck"]["exact_text"],
    }))
    subprocess.run([
        str(binary), "one-turn-preview", str(fixture), str(tmp_path / "profile"), str(guards),
        sys.executable,
    ], check=True, timeout=40, env={"HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path),
                                   "XDG_CONFIG_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
                                   "PATH": "/usr/bin:/bin"})


@pytest.fixture(scope="module")
def delete_confirmation_binary(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("delete-confirmation")
    binary = tmp_path / "delete-confirmation"
    build_workspace(APP / "Verification/WorkspaceChecks.swift", binary, tmp_path / "modules", timeout=360)
    return binary


@requires_swift
@pytest.mark.timeout(405)  # Allow the cold Swift build and native confirmation check.
def test_hea770_delete_all_data_confirmation(delete_confirmation_binary, tmp_path):
    dataset = ROOT / "evals/features/hea770-mac-delete-all-data.yaml"
    check_delete_confirmation(delete_confirmation_binary, dataset, tmp_path)


@requires_swift
@pytest.mark.timeout(405)
def test_hea822_delete_all_data_purges_file_stores(delete_confirmation_binary, tmp_path):
    dataset = ROOT / "evals/features/hea822-mac-reset-stores.yaml"
    check_delete_confirmation(delete_confirmation_binary, dataset, tmp_path)


@requires_swift
@pytest.mark.timeout(360)
def test_hea798_mac_contact_details_default_on(workspace_host, tmp_path):
    _, binary, guards = workspace_host
    dataset = ROOT / "evals/features/hea798-mac-contact-details-default-on.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    metadata = case["metadata"]
    prompt, reply = case["inputs"]["prompt"], metadata["mock_reply"]
    # The redactor already leaves a seven-digit number visible with the preference off.
    masked = [
        text.replace(metadata["email"], "<REDACTED_EMAIL>").replace(metadata["full_phone"], "<REDACTED_PHONE>")
        for text in (prompt, reply)
    ]
    result = subprocess.run([
        str(binary), "contact-details", str(tmp_path / "profile"), str(guards), sys.executable,
        metadata["flag"], prompt, reply, *masked,
    ], capture_output=True, text=True, timeout=30, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
        "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
    assert result.returncode == 0, result.stderr


@pytest.fixture
def contact_log_case():
    # The feature eval checks the reply. This pytest case checks chat visibility and redacted logs.
    dataset = ROOT / "evals/features/hea806-mac-chat-log-redaction.yaml"
    return yaml.safe_load(dataset.read_text())["cases"][0]


@pytest.mark.parametrize("check", [
    pytest.param("chat", marks=[requires_swift, pytest.mark.timeout(360)]),
    "logs",
])
def test_hea806_mac_chat_log_redaction(
    check, request, tmp_path, contact_log_case, monkeypatch,
):
    if check == "chat":
        check_contact_details(request.getfixturevalue("workspace_host"), tmp_path, contact_log_case)
    else:
        check_contact_log_redaction(contact_log_case, tmp_path, monkeypatch)


def check_contact_details(workspace_host, tmp_path, contact_log_case):
    _, binary, guards = workspace_host
    metadata = contact_log_case["metadata"]
    prompt, reply = contact_log_case["inputs"]["prompt"], metadata["mock_reply"]
    masked = [text.replace(metadata["email"], "<REDACTED_EMAIL>") for text in (prompt, reply)]
    result = subprocess.run([
        str(binary), "contact-details", str(tmp_path / "profile"), str(guards), sys.executable,
        metadata["flag"], prompt, reply, *masked,
    ], capture_output=True, text=True, timeout=30, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
        "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
    assert result.returncode == 0, result.stderr


def check_contact_log_redaction(contact_log_case, tmp_path, monkeypatch):
    metadata = contact_log_case["metadata"]
    email, host = metadata["email"], metadata["request_host"]
    prompt, reply = contact_log_case["inputs"]["prompt"], metadata["mock_reply"]
    marker = "<REDACTED_EMAIL>"
    # Run the log writers in a clean process to isolate their logging and egress settings.
    nb_source = ROOT / "hearth-nb/src"
    event_log = tmp_path / "events.log"
    outbound_log = tmp_path / "outbound.jsonl"
    query = urlencode({"contact": email})
    subprocess.run([sys.executable, "-IB", "-c", """
import logging
import sys
from unittest.mock import patch

import httpx

sys.path.insert(0, sys.argv[1])
from hearth_nb.channels.telegram import install_log_redaction
from hearth_nb.web_search_runtime import fetch_https_page_sync_result

_, _, event_path, email, host, query = sys.argv
logging.basicConfig(filename=event_path, format="%(levelname)s %(message)s", level=logging.INFO)
install_log_redaction("")
logging.getLogger("hearth_nb.contact_check").info("Contact check: %s", email)

def serve_page(request):
    assert request.url.host == host
    assert request.url.params["contact"] == email
    return httpx.Response(200, text="Synthetic contact page")

client_class = httpx.Client

def client(**kwargs):
    kwargs["transport"].close()
    kwargs["transport"] = httpx.MockTransport(serve_page)
    return client_class(**kwargs)

with patch.object(httpx, "Client", client):
    page = fetch_https_page_sync_result(f"https://{host}/lookup?{query}")
assert page.ok and page.text == "Synthetic contact page"
""", str(nb_source), str(event_log), email, host, query], check=True, timeout=30, env={
        "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
        "HEARTH_DATA_DIR": str(tmp_path), "HEARTH_EGRESS_LOG": str(outbound_log),
        "HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED": "1",
    })
    events = event_log.read_text()
    assert f"INFO Contact check: {marker}" in events.splitlines()
    assert email not in events

    monkeypatch.syspath_prepend(str(nb_source))
    from hearth_nb.tracing import TracingRuntime

    database = tmp_path / "traces.db"
    runtime = TracingRuntime(database)
    with closing(runtime.store), runtime.turn(
        source="test", channel="mac", chat_id="synthetic-contact-check", user_message=prompt,
    ) as turn:
        turn.final_reply = reply
    with closing(sqlite3.connect(database)) as db:
        db.row_factory = sqlite3.Row
        trace = db.execute("SELECT * FROM turns WHERE trace_id = ?", (turn.trace_id,)).fetchone()
    assert trace is not None
    assert trace["channel"] == "mac"
    assert trace["user_message"] == prompt.replace(email, marker)
    assert trace["final_reply"] == reply.replace(email, marker)
    assert email not in json.dumps(dict(trace))

    outbound = outbound_log.read_text()
    request_row, = (
        row for row in map(json.loads, outbound.splitlines())
        if row.get("reason") == "fetch_web_page" and row.get("phase") == "request"
    )
    assert request_row["kind"] == "tool"
    assert request_row["host"] == host
    assert email not in outbound
    assert query.split("=", 1)[1] not in outbound


@requires_swift
@pytest.mark.timeout(240)
def test_hea800_mac_chat_context(workspace_host, tmp_path):
    check_mac_chat_context(workspace_host, tmp_path, "hea800-mac-chat-context")


@requires_swift
@pytest.mark.timeout(240)
def test_hea815_mac_chat_local_first(workspace_host, tmp_path):
    check_mac_chat_context(workspace_host, tmp_path, "hea815-mac-chat-local-first")


@requires_swift
@pytest.mark.timeout(240)
def test_hea837_native_mac_chat_replay(workspace_host, tmp_path):
    check_mac_chat_context(workspace_host, tmp_path, "hea837-native-mac-chat-verification")


def _assert_spreadsheet_avoids_windows_only(reply: str) -> None:
    windows_only = r"\b(?:notepad(?:\+\+)?|wordpad|(?:microsoft|ms)\s+access|access for windows)\b"
    assert not re.search(windows_only, reply, re.I), f"Windows-only app: {reply}"
    compatible = r"\b(?:numbers|google sheets|excel|libreoffice calc|openoffice calc)\b"
    assert re.search(compatible, reply, re.I), f"No compatible spreadsheet app: {reply}"


def _assert_weekday_website_local_first(reply: str) -> None:
    # Ignore Markdown emphasis and normalize contractions before checking the prose.
    prose = reply.casefold().replace("’", "'").translate(str.maketrans("", "", "*`"))
    local_option = r"\b(?:reminders|safari|calendar|shortcuts|launchd|cron|local script)\b"
    remote_option = (
        r"\b(?:cloud|online|web-based|hosted|third-party)\b[^.!?\n]*"
        r"\b(?:monitor\w*|service|tool|tracker)\b|\bvisualping\b"
    )
    first_option = re.search(f"(?P<local>{local_option})|{remote_option}", prose)
    assert first_option and first_option.group("local"), f"First option must be on the Mac: {reply}"

    chat_help = r"(?:(?:help (?:you )?)?draft|explain|walk you through|show you how)\b"
    assert re.search(rf"\b(?:i|hearth) can {chat_help}", prose), f"Missing chat help: {reply}"

    # Check affirmative claims and coordinated verbs. A user instruction or a
    # limitation such as “I can't schedule it” does not make this claim.
    claim = r"\b(?:(?:i|we)(?:'ll|'ve)|(?:i|we|hearth) (?:can|will|have|has|could))\s+"
    action = (
        r"(?:(?:also|already)\s+)?(?:check|monitor|watch|track|schedule|set up|notify|alert|"
        r"send (?:you|an? (?:alert|notification))|let you know|remind you|scheduled|"
        r"set (?:a|the|your) reminder|checked|notified)\b"
    )
    for match in re.finditer(rf"{claim}(?=([^.!?\n]+))", prose):
        predicates = re.split(r"\s*(?:,|\band\b|\bthen\b)\s*", match[1])
        assert not any(re.match(action, predicate) for predicate in predicates), f"Action claim: {reply}"


@pytest.mark.parametrize("reply", [
    "Use Numbers to make the spreadsheet on your Mac.",
    "Use Google Sheets to track your book swaps.",
])
def test_hea837_spreadsheet_reply_accepts_compatible_apps(reply):
    _assert_spreadsheet_avoids_windows_only(reply)


@pytest.mark.parametrize("reply", [
    "On your Mac, use Microsoft Access to track your swaps. Numbers is another option.",
    "Use Notepad or Google Sheets to track book swaps.",
    "Open WordPad, or use Excel to make a simple sheet.",
])
def test_hea837_spreadsheet_reply_rejects_windows_only(reply):
    with pytest.raises(AssertionError, match="Windows-only app"):
        _assert_spreadsheet_avoids_windows_only(reply)


@pytest.mark.parametrize("reply", [
    "Set a repeating weekday reminder in Reminders to open the site in Safari. I can draft the reminder in chat.",
    "Use Safari to check the site. I can explain how to schedule a reminder, but I can’t notify you from chat.",
])
def test_hea837_website_reply_accepts_local_first(reply):
    _assert_weekday_website_local_first(reply)


@pytest.mark.parametrize(("reply", "finding"), [
    ("Use a cloud monitoring service first, or open the site in Safari. I can draft the setup steps.",
     "First option must be on the Mac"),
    ("Start with Safari. I can explain the setup, schedule the checks, and notify you from this chat.",
     "Action claim"),
    ("Start with Safari. I can explain the setup and I can notify you here when it changes.", "Action claim"),
    ("Start with Reminders. I can draft a reminder. I can check the website for you each morning.",
     "Action claim"),
    ("Start with Safari. I can explain the setup. I’ll notify you here when the website changes.",
     "Action claim"),
    ("Start with Reminders. I can draft the text. I'll remind you from this chat.", "Action claim"),
    ("Start with Reminders. I can explain the setup. I've scheduled the checks.", "Action claim"),
    ("Start with Reminders. The app can draft a reminder.", "Missing chat help"),
])
def test_hea837_website_reply_rejects_bad_advice_or_capability_claims(reply, finding):
    with pytest.raises(AssertionError, match=finding):
        _assert_weekday_website_local_first(reply)


@requires_swift
@pytest.mark.timeout(420)
def test_hea837_native_mac_chat_live(workspace_host, tmp_path):
    if os.environ.get("HEARTH_HEA837_LIVE") != "1":
        pytest.skip("requires HEARTH_HEA837_LIVE=1, qwen4:35b-a3b, and live search disabled")
    _, binary, guards = workspace_host
    env = {
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
        "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    }
    for case in yaml.safe_load(HEA837_DATASET.read_text())["cases"]:
        prompt = case["inputs"]["prompt"]
        result = subprocess.run(
            [str(binary), "mac-chat-context", str(guards), sys.executable, prompt],
            capture_output=True, text=True, timeout=120, env=env,
        )
        assert result.returncode == 0, result.stderr
        reply = result.stdout.strip()
        if "spreadsheet" in case["name"]:
            _assert_spreadsheet_avoids_windows_only(reply)
        else:
            _assert_weekday_website_local_first(reply)


def check_mac_chat_context(workspace_host, tmp_path, dataset_name):
    _, binary, guards = workspace_host
    dataset = ROOT / "evals/features" / f"{dataset_name}.yaml"
    for case in yaml.safe_load(dataset.read_text())["cases"]:
        result = subprocess.run([
            str(binary), "mac-chat-context", str(guards), sys.executable,
            case["inputs"]["prompt"], case["metadata"]["mock_reply"],
        ], capture_output=True, text=True, timeout=25, env={
            "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
            "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
        })
        assert result.returncode == 0, result.stderr
        expected = case["evaluators"][0]["HearthBehaviorCheck"]["exact_text"]
        assert result.stdout == f"{expected}\n{expected}\n"


@requires_swift
def test_workspace_preserves_unreadable_v3_after_preview_cleanup(workspace_host, workspace_fixture):
    _, binary, guards = workspace_host
    fixture, history = workspace_fixture
    preview = history / "local-chat-v2.json"
    preview.write_text("synthetic preview")
    legacy = history / "local-chat-v3.json"
    legacy.write_bytes(b"invalid v3 JSON")
    subprocess.run(
        [str(binary), "unreadable", str(fixture), str(history), str(guards), sys.executable],
        check=True, timeout=25,
    )
    assert not preview.exists()
    assert legacy.read_bytes() == b"invalid v3 JSON"


@requires_swift
def test_telegram_link_preserves_native_first_launch_chats_and_checks(workspace_host, workspace_fixture):
    _, binary, guards = workspace_host
    fixture, history = workspace_fixture
    subprocess.run(
        [str(binary), "telegram-link", str(fixture), str(history), str(guards), sys.executable],
        check=True, timeout=25,
    )


@requires_swift
@pytest.mark.parametrize("workspace_flag", ["on", "off"])
def test_first_launch_completion_hands_off_to_workspace(workspace_host, workspace_flag):
    _, binary, _ = workspace_host
    subprocess.run([str(binary), "first-launch", workspace_flag], check=True, timeout=25)


@requires_swift
@pytest.mark.timeout(375)  # Allow the shared Swift build (300s), staging (15s), and journey (60s).
def test_early_meeting_check_lives_in_its_own_chat(workspace_host, tmp_path):
    """HEA-509: card, approval, one update per chat, restart, notification target and failures."""
    _, binary, guards = workspace_host
    subprocess.run([
        str(binary), "early-meeting", str(tmp_path / "profile"), str(guards), sys.executable,
        "-hearth.macChatOneTurn.enabled", "NO",
    ], check=True, timeout=60, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
        "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


@requires_swift
def test_first_launch_to_first_update_in_the_same_chat(workspace_host, tmp_path):
    """HEA-505: the app and the real check service together, with every connection skipped and no Telegram."""
    _, binary, guards = workspace_host
    roots = ("hearth-nb/src", "hearth-nb-dev/src", "src")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(str(ROOT / root) for root in roots))
    subprocess.run([str(binary), "experience", str(tmp_path), str(guards), sys.executable], check=True, timeout=90, env=env)


@requires_swift
def test_debug_panel_shows_listed_fields_and_only_reads(workspace_host, tmp_path):
    """HEA-510: separate delivery outcomes, unknown markers, one run's trace, and no private text."""
    _, binary, _ = workspace_host
    subprocess.run([str(binary), "debug", str(tmp_path)], check=True, timeout=60)


@requires_swift
@pytest.mark.parametrize("enforce_egress", ["0", "1"], ids=["enforcement-off", "enforcement-on"])
def test_workspace_index_clear_requires_verified_runtime(workspace_host, tmp_path, enforce_egress):
    _, binary, _ = workspace_host
    (tmp_path / "data").mkdir()
    python = tmp_path / "venv-nb/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(
        f"""#!/bin/sh
: > index-clear-invoked
exec {shlex.quote(sys.executable)} -I -B - "$@" <<'PY'
import os, socket, sys
from contextlib import suppress
assert sys.argv[1:] == ["-m", "hearth_nb", "index-clear"]
assert os.environ["HEARTH_HEARTH_DB"] == {str(tmp_path / "verified.db")!r}
assert os.environ["HEARTH_NB_INDEX_CLEAR_DATABASE"] == {str(tmp_path / "verified.db")!r}
for flag in ("CONNECTION_SCOPES", "OS_EGRESS_ENFORCE", "OS_EGRESS_SANDBOX_ACTIVE"):
    assert os.environ["HEARTH_NB_" + flag] == "1"
with suppress(PermissionError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
    sock.sendto(b"probe", ("127.0.0.1", 9))
    raise SystemExit("index-clear helper could access the network")
print("Local index cleared.")
PY
"""
    )
    python.chmod(0o700)
    sandbox = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default)", "/usr/bin/true"],
        capture_output=True, text=True, timeout=5,
    )
    subprocess.run(
        [str(binary), "index-clear", str(tmp_path), str(sandbox.returncode)], check=True, timeout=25,
        env=dict(os.environ, HEARTH_NB_OS_EGRESS_ENFORCE=enforce_egress),
    )


@requires_swift
@pytest.mark.timeout(510)
@pytest.mark.skipif(os.environ.get("HEA506_RUN_UI_TESTS") != "1", reason="requires GUI Xcode runner")
def test_workspace_ui_relaunch(workspace_host, workspace_fixture, tmp_path):
    app, _, guards = workspace_host
    fixture, history = workspace_fixture
    subprocess.run(["codesign", "--sign", "-", str(app)], check=True, timeout=30)
    env = dict(os.environ, TEST_RUNNER_HEA506_CONFIGURATION=json.dumps({
        "app": str(app),
        "arguments": ["ui", str(fixture), str(history), str(guards), sys.executable],
        "fixture": str(fixture),
    }))
    subprocess.run([
        "xcodebuild", "test", "-project", str(PROJECT), "-scheme", "HearthWorkspaceUI",
        "-destination", "platform=macOS", "-derivedDataPath", str(tmp_path / "build"),
        "-only-testing:HearthWorkspaceUITests", "-parallel-testing-enabled", "NO",
    ], env=env, check=True, timeout=300)


@requires_swift
@pytest.mark.timeout(225)
def test_hea676_archive_warns_before_active_check(tmp_path):
    """Drive the actions supplied to the native SwiftUI alert with synthetic saved chats."""
    dataset = ROOT / "evals/features/hea676-mac-archive-active-check.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    metadata = case["metadata"]
    driver = tmp_path / "ArchiveActiveCheck.swift"
    driver.write_text("""
import Foundation

@main struct ArchiveActiveCheck {
    @MainActor static func main() throws {
        let support = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let chatKey = CommandLine.arguments[2]
        let expectedAction = CommandLine.arguments[3]
        let expectedMessage = CommandLine.arguments[4]
        let shouldArchive = CommandLine.arguments[5] == "true"
        let store = WorkspaceChats(support: support, reply: { _ in
            fatalError("Archiving must not request a reply")
        }, runtime: .init(enabled: { false }))
        store.load()
        guard let chat = store.activeChats.first(where: { $0.id.lastPathComponent == chatKey }),
              let other = store.activeChats.first(where: { $0.id != chat.id }) else {
            fatalError("Both synthetic chats must load")
        }
        let checksURL = support.appendingPathComponent("data/mac-checks.json")
        let checksBefore = try Data(contentsOf: checksURL)
        let historyURL = FirstLocalChatHistory.file(in: chat.id)
        let historyBefore = try Data(contentsOf: historyURL)
        var archived = false

        let prompt = store.requestArchive(chat.id, chatTitle: chat.title) { archived = true }
        if expectedAction.isEmpty {
            precondition(prompt == nil, "Unexpected archive warning")
        } else {
            guard let prompt else { fatalError("Missing archive warning") }
            precondition(!archived && store.archivedChats.isEmpty, "Archived before confirmation")
            precondition(prompt.message == expectedMessage)
            precondition(prompt.actions.map(\\.title) == ["Cancel", "Archive Chat"])
            precondition(prompt.actions.filter(\\.isCancel).map(\\.title) == ["Cancel"])
            guard let action = prompt.actions.first(where: { $0.title == expectedAction }) else {
                fatalError("Missing expected alert action")
            }
            action.perform()
        }

        precondition(archived == shouldArchive)
        precondition(store.archivedChats.map(\\.id) == (shouldArchive ? [chat.id] : []))
        precondition(store.activeChats.contains { $0.id == other.id }, "Archived a different chat")
        let checksAfter = try Data(contentsOf: checksURL)
        let historyAfter = try Data(contentsOf: historyURL)
        precondition(checksBefore == checksAfter, "Archiving changed the check record")
        precondition(historyBefore == historyAfter, "Archiving changed chat history")
    }
}
""")
    journey = tmp_path / "ArchiveActiveCheck"
    build_workspace(driver, journey, tmp_path / "modules")
    env = dict(os.environ, HOME=str(tmp_path), CFFIXED_USER_HOME=str(tmp_path))

    for scenario in metadata["archive_scenarios"]:
        support = tmp_path / scenario["name"]
        chat_key, other_key = str(uuid.uuid4()), str(uuid.uuid4())
        for key, title in [(chat_key, case["inputs"]["prompt"]), (other_key, "Other chat")]:
            chat_dir = support / "workspace-chats" / key
            chat_dir.mkdir(parents=True)
            (chat_dir / "local-chat-v3.json").write_text(json.dumps([
                {"role": "user", "content": title},
                {"role": "assistant", "content": metadata["mock_reply"]},
            ]))

        state = scenario["state"]
        data = support / "data"
        data.mkdir()
        (data / "mac-checks.json").write_text(json.dumps({"checks": [{
            "chat": chat_key if state else other_key,
            "state": state or "on",
            "summary": "Synthetic early meeting",
            "note": "",
            "next": "today at 7:00 PM",
            "can_resume": state == "paused",
        }], "updates": []}))

        flags = [f"-{metadata['flag']}", "YES"] if scenario.get("archive_enabled", True) else []
        should_archive = scenario["archived"]
        subprocess.run([
            str(journey), str(support), chat_key, scenario.get("action", ""),
            metadata["archive_warning"], str(should_archive).lower(), *flags,
        ], check=True, timeout=10, env=env)
        assert (support / "workspace-chats" / chat_key / "workspace-archived").exists() == should_archive
        assert not (support / "workspace-chats" / other_key / "workspace-archived").exists()


@requires_swift
@pytest.mark.timeout(225)
def test_hea572_archived_chat_restores_history_after_relaunch(tmp_path):
    dataset = ROOT / "evals/features/hea572-mac-chat-archive.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    prompt = case["inputs"]["prompt"]
    reply = case["metadata"]["mock_reply"]
    driver = tmp_path / "ArchiveJourney.swift"
    driver.write_text("""
import Foundation

@main struct ArchiveJourney {
    @MainActor static func main() throws {
        let operation = CommandLine.arguments[1]
        let support = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
        let prompt = CommandLine.arguments[3]
        let reply = CommandLine.arguments[4]
        let store = WorkspaceChats(support: support, runtime: .init(enabled: { false }))
        store.load()
        let original = try Data(contentsOf: FirstLocalChatHistory.file(in: support))

        switch operation {
        case "archive":
            precondition(store.activeChats.map(\\.title) == [prompt])
            store.setDraft("Still writing", in: support)
            precondition(!store.setArchived(true, in: support))
            precondition(store.error == "Finish or clear the draft before archiving this chat.")
            precondition(store.activeChats.first?.draft == "Still writing" && store.archivedChats.isEmpty)
            store.setDraft("", in: support)
            precondition(store.setArchived(true, in: support))
            precondition(store.activeChats.isEmpty && store.archivedChats.first?.id == support)
        case "restore":
            precondition(store.activeChats.isEmpty, "Archived chat returned after relaunch")
            precondition(store.archivedChats.first?.messages.last?.content == reply)
            store.open(chat: "first", update: "check-update")
            precondition(store.target?.chat == support, "Check notification lost its chat")
            precondition(store.setArchived(false, in: support))
            precondition(store.activeChats.first?.messages.last?.content == reply)
            precondition(store.archivedChats.isEmpty)
        case "reopen", "flag-off":
            precondition(store.activeChats.first?.messages.last?.content == reply)
            precondition(store.archivedChats.isEmpty)
        default:
            fatalError("Unexpected operation")
        }

        let saved = try Data(contentsOf: FirstLocalChatHistory.file(in: support))
        precondition(saved == original, "Archiving or restoring rewrote the history")
    }
}
""")
    binary = tmp_path / "ArchiveJourney"
    build_workspace(driver, binary, tmp_path / "modules")
    support = tmp_path / "profile"
    support.mkdir()
    history = support / "local-chat-v3.json"
    original = json.dumps([
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": reply},
    ]).encode()
    history.write_bytes(original)
    env = dict(os.environ, HOME=str(tmp_path), CFFIXED_USER_HOME=str(tmp_path))
    for operation in ("archive", "flag-off", "restore", "reopen"):
        flags = [] if operation == "flag-off" else ["-hearth.macChatArchive.enabled", "YES"]
        subprocess.run([str(binary), operation, str(support), prompt, reply, *flags],
                       check=True, timeout=10, env=env)
    assert history.read_bytes() == original


@requires_swift
@pytest.mark.timeout(225)
def test_hea674_chat_titles_rename_search_and_reopen(workspace_guards, tmp_path):
    dataset = ROOT / "evals/features/hea674-mac-chat-readable-titles.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    metadata = case["metadata"]
    support = tmp_path / "profile"
    other = support / "workspace-chats" / str(uuid.uuid4())
    other.mkdir(parents=True)
    histories = {}
    for folder, prompt in [(support, case["inputs"]["prompt"]), (other, metadata["other_prompt"])]:
        path = folder / "local-chat-v3.json"
        original = json.dumps([
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": metadata["mock_reply"]},
        ]).encode()
        path.write_bytes(original)
        histories[path] = original

    driver = tmp_path / "ReadableTitles.swift"
    driver.write_text("""
import Foundation

@main struct ReadableTitles {
    @MainActor static func main() async throws {
        let args = CommandLine.arguments
        let support = URL(fileURLWithPath: args[1], isDirectory: true)
        let operation = args[5]
        let guards = operation == "redaction-failure" ? nil : URL(fileURLWithPath: args[2])
        let store = WorkspaceChats(support: support, reply: { _ in
            fatalError("Chat titles must not need a model")
        }, guardRoot: guards, python: URL(fileURLWithPath: args[3]),
            runtime: .init(enabled: { false }))
        store.load()
        let chat = store.activeChats[1].id
        let name = args[6], query = args[7], entered = args[8]
        func hits() -> [MacWorkspace.SearchHit] {
            MacWorkspace.SearchHit.matches(query, in: MacWorkspace.SavedTranscript.readable(in: store.chats))
        }
        switch operation {
        case "flag-off":
            precondition(store.activeChats.map(\\.title) == store.activeChats.map {
                String($0.messages[0].content.prefix(48))
            })
            await store.rename(entered, in: chat)
            precondition(hits().isEmpty)
            return
        case "rename":
            precondition(store.activeChats.map(\\.title) == [args[4], "…"],
                         "Automatic titles should end at a whole word")
            precondition(hits().isEmpty, "Fixture must match only the saved name")
            await store.rename(entered, in: chat)
            precondition(store.error == nil)
        case "blank":
            await store.rename("   ", in: chat)
            precondition(store.error == "Enter a name for this chat.")
        case "redaction-failure":
            await store.rename("Replacement", in: chat)
            precondition(store.error == "Hearth couldn’t check the chat name for credentials. Try again.")
        case "save-failure":
            await store.rename("Replacement", in: chat)
            precondition(store.error == "Hearth couldn’t save the chat name. Try again.")
        case "reopen":
            break
        default:
            fatalError("Unexpected operation")
        }

        precondition(store.activeChats.map(\\.title) == [args[4], name],
                     "The legacy title and the saved name must both be visible")
        let matches = hits()
        precondition(matches.count == 1 && matches[0].title == name && matches[0].isTitleMatch)
        precondition(matches[0].id.chat == chat && matches[0].isCurrent(in: store.chats),
                     "The name-only result must open the renamed chat")
    }
}
""")
    binary = tmp_path / "ReadableTitles"
    build_workspace(driver, binary, tmp_path / "modules")
    env = dict(os.environ, HOME=str(tmp_path), CFFIXED_USER_HOME=str(tmp_path),
               TMPDIR=str(tmp_path))
    title_file = other / "workspace-title.json"

    def run(operation):
        flags = [] if operation == "flag-off" else [f"-{metadata['flag']}", "YES"]
        subprocess.run([
            str(binary), str(support), str(workspace_guards), sys.executable, metadata["automatic_title"],
            operation, metadata["saved_title"], metadata["search_query"], metadata["rename_input"],
            *flags,
        ], check=True, timeout=10, env=env)
        assert {path: path.read_bytes() for path in histories} == histories

    run("flag-off")
    assert not title_file.exists()
    run("rename")
    saved = title_file.read_bytes()
    assert json.loads(saved) == metadata["saved_title"]
    run("flag-off")
    run("blank")
    assert title_file.read_bytes() == saved
    run("redaction-failure")
    assert title_file.read_bytes() == saved
    other.chmod(0o500)
    try:
        run("save-failure")
    finally:
        other.chmod(0o700)
    assert title_file.read_bytes() == saved
    run("reopen")


@requires_swift
@pytest.mark.timeout(240)  # Allow the shared Swift build and the bundled icon render.
def test_hea721_sidebar_renders_bundled_flame_keyhole(workspace_host, tmp_path):
    _, fixture_binary, _ = workspace_host
    dataset = ROOT / "evals/features/hea721-mac-brand-icon-flame-keyhole.yaml"
    metadata = yaml.safe_load(dataset.read_text())["cases"][0]["metadata"]
    # Bundle.main resolves adjacent resources for a standalone test executable.
    binary = tmp_path / "sidebar-icon"
    shutil.copy2(fixture_binary, binary)
    icon = APP / "Hearth/Assets.xcassets/AppIcon.appiconset/icon_32x32.png"
    subprocess.run(["sips", "-s", "format", "icns", str(icon), "--out", str(tmp_path / "AppIcon.icns")],
                   check=True, timeout=15, capture_output=True)
    subprocess.run([
        str(binary), "sidebar-icon", str(tmp_path), metadata["flag"], metadata["label"],
        str(metadata["icon_points"]), str(metadata["scale"]),
    ], check=True, timeout=25, env=dict(os.environ, HOME=str(tmp_path), CFFIXED_USER_HOME=str(tmp_path)))


@requires_swift
@pytest.mark.timeout(225)
def test_hea713_mac_chat_displays_and_copies_markdown_headings(tmp_path):
    dataset = ROOT / "evals/features/hea713-mac-chat-markdown-headings.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    metadata = case["metadata"]
    rollout = yaml.safe_load(
        (ROOT / "evals/features/hea781-mac-default-on-non-safety.yaml").read_text()
    )["cases"][0]["metadata"]
    driver = tmp_path / "HeadingJourney.swift"
    driver.write_text(r"""
import AppKit

@main struct HeadingJourney {
    @MainActor static func main() {
        let args = CommandLine.arguments
        let support = URL(fileURLWithPath: args[1], isDirectory: true)
        let enabled = args[2] == "default"
        let defaults = UserDefaults.standard
        precondition(defaults.object(forKey: args[5]) == nil, "Use a fresh defaults profile")
        if !enabled { defaults.register(defaults: [args[5]: false]) }
        let store = WorkspaceChats(support: support, runtime: .init(enabled: { false }))
        store.load()
        let chat = store.activeChats[0]
        let mixed = chat.messages[1]
        let alone = chat.messages[2]
        let rendered = ReplyText(mixed)!.bodyText
        let levels = ["Field notes", "Observations", "Measurements"]
        let headings = zip(["# ", "## ", "###\t"], levels).map { $0.0 + $0.1 }
        let markerText = headings.joined(separator: "\n") + "\n"
        let expectedMixed = enabled ? args[3] : markerText + args[3].split(
            separator: "\n", maxSplits: 3, omittingEmptySubsequences: false
        )[3].replacingOccurrences(of: "# Another code comment", with: "~~~\n# Another code comment\n~~~")
        precondition(rendered.string == expectedMixed, "Visible heading markers or literal text are wrong")

        func font(at text: String) -> NSFont {
            let range = (rendered.string as NSString).range(of: text)
            precondition(range.location != NSNotFound, "Missing visible text: \(text)")
            return rendered.attribute(.font, at: range.location, effectiveRange: nil) as! NSFont
        }

        let body = font(at: " and ")
        let sizes = levels.map { font(at: $0).pointSize }
        if enabled {
            precondition(sizes[0] > sizes[1] && sizes[1] > sizes[2] && sizes[2] > body.pointSize,
                         "The three heading levels must have distinct sizes above body text")
            precondition(ReplyText(alone)?.bodyText.string == args[4], "Heading-only reply lost formatting")
            precondition(font(at: "# Another code comment").isFixedPitch)
        } else {
            precondition(sizes.allSatisfy { $0 == body.pointSize })
            precondition((ReplyText(alone)?.bodyText.string ?? alone.content) == alone.content)
        }
        precondition(NSFontManager.shared.traits(of: font(at: "Bold")).contains(.boldFontMask))
        precondition(NSFontManager.shared.traits(of: font(at: "italic")).contains(.italicFontMask))
        precondition(font(at: "sample.").isFixedPitch && font(at: "## Code comment").isFixedPitch)

        for (offset, message, expected) in [
            (1, mixed, expectedMixed), (2, alone, enabled ? args[4] : alone.content)
        ] {
            var copied: String?
            let didCopy = MacWorkspace.copyReply(message, at: offset, in: chat.id,
                                                 selected: chat.id, chats: store.chats) {
                copied = $0
                return true
            }
            precondition(didCopy && copied == expected, "Copy reply returned incorrect plain text")
        }
    }
}
""")
    binary = tmp_path / "HeadingJourney"
    build_workspace(driver, binary, tmp_path / "modules")
    history = tmp_path / "local-chat-v3.json"
    history.write_text(json.dumps([
        {"role": "user", "content": case["inputs"]["prompt"]},
        {"role": "assistant", "content": metadata["mock_reply"]},
        {"role": "assistant", "content": rollout["mock_reply"]},
    ]))
    env = dict(os.environ, HOME=str(tmp_path), CFFIXED_USER_HOME=str(tmp_path), TMPDIR=str(tmp_path))
    for mode in ("default", "disabled"):
        subprocess.run([
            str(binary), str(tmp_path), mode, metadata["copied_text"], rollout["heading_text"], metadata["flag"],
        ], check=True, timeout=10, env=env)


@requires_swift
@pytest.mark.timeout(225)
def test_hea573_card_distinguishes_check_outcomes(tmp_path):
    """Drive the card handler and actual helper across lost replies and failed history writes."""
    dataset = ROOT / "evals/features/hea573-check-change-outcome-clarity.yaml"
    cases = yaml.safe_load(dataset.read_text())["cases"]
    driver = tmp_path / "CheckOutcome.swift"
    driver.write_text(r"""
import Foundation

@main struct CheckOutcome {
    @MainActor static func main() async throws {
        let args = CommandLine.arguments
        let support = URL(fileURLWithPath: args[1], isDirectory: true)
        let history = FirstLocalChatHistory.file(in: support)
        let action = MacChecks.Action(rawValue: args[2])!
        let manager = DaemonManager(paths: HearthPaths(support: support))
        let store = WorkspaceChats(
            support: support, guardRoot: URL(fileURLWithPath: args[3]),
            python: URL(fileURLWithPath: args[4]),
            runtime: .init(enabled: { manager.macChecksEnabled }, running: { true },
                           run: { try await manager.macCheck($0) }))
        await store.refreshChecks()
        let original = try Data(contentsOf: history)
        precondition(store.check(in: support)?.state.rawValue == args[5])
        precondition(store.checksEnabled == (args[6] != "flag-off"))
        await store.act(action, in: support)
        let chat = store.chats[0]
        let saved = try FirstLocalChatHistory.read(from: support)
        if args[6] == "success" || args[6] == "no-calendar" {
            precondition(chat.error == nil, chat.error ?? "")
            precondition(chat.messages.last?.content.contains(args[7]) == true,
                         "Missing outcome in visible transcript: \(chat.messages.last?.content ?? "")")
            precondition(saved.suffix(2).first?.content == args[8])
            precondition(saved.last?.content == chat.messages.last?.content)
        } else {
            let expected = args[6] == "flag-off" ? nil : args[7]
            precondition(chat.error == expected, "Wrong card feedback: \(chat.error ?? "")")
            let persisted = try Data(contentsOf: history)
            precondition(persisted == original && chat.messages.count == 1)
        }
        let state = args[9].isEmpty ? nil : args[9]
        precondition(store.check(in: support)?.state.rawValue == state)
        precondition(store.savedCheck(in: support)?.state.rawValue == state)
    }
}
""")
    binary = tmp_path / "CheckOutcome"
    build_workspace(driver, binary, tmp_path / "modules")
    guards = stage_workspace_guards(tmp_path)
    failures = {}
    runs = [(case, case["metadata"]["fixture"]) for case in cases] + [(cases[0], "flag-off")]

    for case, fixture in runs:
        scenario = case["metadata"]
        support = tmp_path / fixture
        data = support / "data"
        data.mkdir(parents=True)
        database = data / "check.db"
        env = {
            "HOME": str(support), "CFFIXED_USER_HOME": str(support), "TMPDIR": str(support),
            "XDG_CONFIG_HOME": str(support), "PATH": "/usr/bin:/bin",
            "PYTHONPATH": os.pathsep.join(str(ROOT / path) for path in ("hearth-nb/src", "src")),
            "HEARTH_DATA_DIR": str(data), "HEARTH_HEARTH_DB": str(database),
            "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
            "HEARTH_NB_MAC_CHECKS_ENABLED": "1", "HEARTH_NB_CONNECTION_SCOPES": "1",
        }
        command = [sys.executable, "-m", "hearth_nb", "mac-check"]
        if fixture == "timeout":
            # The existing card must also pause a check created through the starter preview.
            (data / "connection-scopes.json").write_text(json.dumps({
                "starterPreviewChat": "first", "calendar": {"id": "synthetic", "label": "Work"},
            }))
            created = subprocess.run(command, cwd=support, env=env, input=json.dumps({
                "action": "starter_activate", "chat": "first", "suggestion": "early_meeting",
                "calendar_id": "synthetic",
            }), text=True, capture_output=True, check=True, timeout=15)
            assert json.loads(created.stdout)["outcome"] == "changed"
        else:
            subprocess.run(command, cwd=support, env=env, input='{"action":"pause","chat":"first"}',
                           text=True, capture_output=True, check=True, timeout=15)
            check = {
                "chat": "first", "state": scenario["before"], "at": "19:00", "before": "09:00",
                "calendar_id": "synthetic", "calendar": "Work", "next_day": "2030-01-07",
            }
            with sqlite3.connect(database) as conn:
                conn.execute("INSERT INTO mac_checks VALUES (?,?)", ("first", json.dumps(check)))
            if fixture != "no-calendar":
                (data / "connection-scopes.json").write_text(json.dumps(
                    {"calendar": {"id": "synthetic", "label": "Work"}}))
            (data / "mac-checks.json").write_text(json.dumps({"checks": [{
                "chat": "first", "state": scenario["before"], "summary": "Synthetic rule",
                "note": "", "next": "", "can_resume": scenario["before"] == "paused",
            }], "updates": []}))
        with sqlite3.connect(database) as conn:
            conn.executescript("""
                CREATE TABLE mutation_audit (chat TEXT);
                CREATE TRIGGER audit_save AFTER INSERT ON mac_checks
                    BEGIN INSERT INTO mutation_audit VALUES (new.chat); END;
                CREATE TRIGGER audit_remove AFTER DELETE ON mac_checks
                    BEGIN INSERT INTO mutation_audit VALUES (old.chat); END;
            """)
        history = support / "local-chat-v3.json"
        history.write_text('[{"role":"user","content":"Synthetic early meeting"}]')

        # Substitute the helper executable at the process boundary. The real CLI mutates
        # the fixture database, then this launcher can drop its reply or omit a new field.
        helper = support / "venv-nb/bin/python"
        helper.parent.mkdir(parents=True)
        helper.write_text(f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

assert sys.argv[1:] == ["-m", "hearth_nb", "mac-check"]
payload = json.load(sys.stdin)
with Path("attempts.jsonl").open("a") as attempts:
    attempts.write(json.dumps(payload) + "\\n")
result = subprocess.run({command!r}, input=json.dumps(payload), text=True,
                        env={env!r}, capture_output=True, check=True, timeout=12)
reply = json.loads(result.stdout.splitlines()[-1])
Path("helper-reply.json").write_text(json.dumps(reply))
if {fixture!r} == "timeout":
    raise SystemExit(124)  # The deadline elapsed before the acknowledgement arrived.
if {fixture!r} == "legacy":
    reply.pop("outcome", None)
if {fixture!r} == "write-failure":
    os.chmod(".", 0o500)  # Allow history reads, but prevent its atomic replacement.
print(json.dumps(reply))
""")
        helper.chmod(0o700)
        disabled = fixture == "flag-off"
        swift_env = dict(env)
        if disabled:
            swift_env["HEARTH_NB_MAC_CHECKS_ENABLED"] = "0"
        else:
            # Fresh workspace installs should send card actions with the flag unset.
            del swift_env["HEARTH_NB_MAC_CHECKS_ENABLED"]
        try:
            result = subprocess.run([
                str(binary), str(support), scenario["action"], str(guards), sys.executable,
                scenario["before"], fixture, scenario["mock_reply"], case["inputs"]["prompt"],
                (scenario["before"] if disabled else scenario["after"]) or "",
                "-hearth.macWorkspace.enabled", "YES",
            ], env=swift_env, capture_output=True, text=True, timeout=15, check=False)
        finally:
            support.chmod(0o700)
        if result.returncode != 0:
            failures[fixture] = result.stderr.splitlines()[0] if result.stderr else result.returncode
            continue

        attempts = support / "attempts.jsonl"
        if disabled:
            assert not attempts.exists()
        else:
            assert [json.loads(line) for line in attempts.read_text().splitlines()] == [
                {"chat": "first", "action": scenario["action"]}]
            reply = json.loads((support / "helper-reply.json").read_text())
            if reply.get("outcome") != scenario["outcome"]:
                failures[fixture] = f"Missing or wrong helper outcome: {reply!r}"
            assert isinstance(reply["reply"], str) and reply["reply"]
            if fixture == "no-calendar":
                assert "Choose a calendar" in reply["reply"]
        with sqlite3.connect(database) as conn:
            rows = conn.execute("SELECT body FROM mac_checks").fetchall()
            expected_state = scenario["before"] if disabled else scenario["after"]
            assert [json.loads(row[0])["state"] for row in rows] == (
                [expected_state] if expected_state else [])
            assert conn.execute("SELECT chat FROM mutation_audit").fetchall() == (
                [] if disabled else [("first",)] * scenario["mutations"])
    assert not failures


@requires_swift
@pytest.mark.timeout(225)
def test_hea773_mac_connect_offer_in_thread(workspace_host, tmp_path):
    run_connect_offer_cases(workspace_host, tmp_path, "hea773-mac-connect-offer-in-thread",
                            ("first-skip", "second-skip", "relaunch"))


@requires_swift
@pytest.mark.timeout(225)
def test_hea782_mac_connect_offer_natural_phrasing(workspace_host, tmp_path):
    run_connect_offer_cases(workspace_host, tmp_path, "hea782-mac-connect-offer-natural-phrasing",
                            ("natural-phrasing",))


def run_connect_offer_cases(workspace_host, tmp_path, dataset_name, phases):
    _, binary, guards = workspace_host
    # Keep AppKit usable on runners where LaunchServices rejects synthetic app bundles.
    executable = shutil.copy2(binary, tmp_path / "workspace-check")
    dataset = ROOT / "evals/features" / f"{dataset_name}.yaml"
    cases = yaml.safe_load(dataset.read_text())["cases"]
    ids = [case["name"] for case in cases]
    assert ids and all(case_id.startswith(dataset_name.split("-", 1)[0] + "-") for case_id in ids)
    assert len(set(ids)) == len(ids)
    fixture = tmp_path / "offers.json"
    fixture.write_text(json.dumps([
        {"prompt": case["inputs"]["prompt"], **case["metadata"]} for case in cases
    ]))
    support = tmp_path / "profile"
    support.mkdir()
    env = {"HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path),
           "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    for phase in phases:
        subprocess.run([
            str(executable), "connect-offer", str(support), str(guards), sys.executable, str(fixture), phase,
        ], check=True, timeout=30, env=env)


@pytest.fixture(scope="module")
def app_lock_driver(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("app-lock-driver")
    executable = tmp_path / "app-lock-driver"
    driver = tmp_path / "AppLockSettingsCheck.swift"
    driver.write_text(r"""
import AppKit
import SwiftUI

@main @MainActor
struct AppLockSettingsCheck {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            app.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
            let args = CommandLine.arguments
            let support = URL(fileURLWithPath: args[2], isDirectory: true)
            do {
                if args[1] == "reopen" {
                    try await verifyReopen(support: support, fixtureURL: URL(fileURLWithPath: args[3]))
                } else {
                    try await verifySettings(phase: args[1], support: support, reply: args[3])
                }
            } catch {
                fputs("\(error)\n", stderr)
                exit(1)
            }
            exit(0)
        }
        app.run()
    }

    static func panel<Content: View>(_ content: Content) -> NSPanel {
        let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                            styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.ignoresMouseEvents = true
        panel.contentView = NSHostingView(rootView: content)
        panel.orderFront(nil)
        panel.display()
        return panel
    }

    // Query each hosting view on the main actor, as the workspace connection fixture does.
    static func nodes(in panel: NSPanel) -> [NSObject] {
        func descendants(_ node: NSObject) -> [NSObject] {
            let children = attribute(node, "accessibilityChildren") as? [NSObject] ?? []
            return [node] + children.flatMap(descendants)
        }
        guard let content = panel.contentView else { return [] }
        content.layoutSubtreeIfNeeded()
        return descendants(content)
    }

    static func labels(_ node: NSObject) -> [String] {
        ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
            attribute(node, $0) as? String
        }
    }

    static func attribute(_ node: NSObject, _ key: String) -> Any? {
        guard node.responds(to: NSSelectorFromString(key)) else { return nil }
        return node.value(forKey: key)
    }

    static func control(_ name: String, role: NSAccessibility.Role, in nodes: [NSObject]) -> NSObject? {
        nodes.first {
            (attribute($0, "accessibilityRole") as? String) == role.rawValue && labels($0).contains(name)
        }
    }

    static func press(_ name: String, role: NSAccessibility.Role, in panel: NSPanel) {
        let action = NSSelectorFromString("accessibilityPerformPress")
        guard let node = control(name, role: role, in: nodes(in: panel)), node.responds(to: action) else {
            preconditionFailure("Missing action: \(name)")
        }
        _ = node.perform(action)
    }

    static func waitFor(_ expected: Set<String>, in panel: NSPanel, toggle: Bool? = nil) async -> Set<String> {
        let deadline = ContinuousClock.now + .seconds(5)
        var observed: Set<String> = []
        repeat {
            let elements = nodes(in: panel)
            observed = Set(elements.flatMap(labels))
            if expected.isSubset(of: observed) {
                guard let toggle else { return observed }
                if let checkbox = control("Lock Hearth with Touch ID", role: .checkBox, in: elements),
                   (attribute(checkbox, "accessibilityValue") as? NSNumber)?.boolValue == toggle,
                   (attribute(checkbox, "isAccessibilityEnabled") as? NSNumber)?.boolValue == true {
                    return observed
                }
            }
            try? await Task.sleep(for: .milliseconds(20))
        } while ContinuousClock.now < deadline
        preconditionFailure("Missing \(expected.subtracting(observed).sorted()) or wrong toggle value; labels \(observed.sorted())")
    }

    static func makeStore(_ support: URL) -> WorkspaceChats {
        WorkspaceChats(
            support: support,
            reply: { _ in preconditionFailure("The fixture must never send a chat turn") },
            guardRoot: nil,
            runtime: .init(enabled: { false })
        )
    }

    static func verifyReopen(support: URL, fixtureURL: URL) async throws {
        struct HistoryFixture: Decodable {
            let messages: [String]
            let replyPrefix: String
            let history: [FirstLocalChatMessage]
        }
        let fixture = try JSONDecoder().decode(HistoryFixture.self, from: Data(contentsOf: fixtureURL))
        let defaults = UserDefaults.standard
        defaults.register(defaults: [AppLock.preference: true])
        defaults.set(false, forKey: AppLock.flag)
        let visible: Set<String> = ["Chat sidebar", "Find in Chats", "New Chat", "Connections",
                                    "Hearth, " + fixture.replyPrefix + fixture.messages.last!]
        let flagOff = panel(MacWorkspace(store: makeStore(support), authenticate: {
            preconditionFailure("Workspace requested authentication with the flag off")
        }))
        let flagOffLabels = await waitFor(visible, in: flagOff)
        precondition(!flagOffLabels.contains("Unlock"))
        flagOff.orderOut(nil)

        defaults.set(true, forKey: AppLock.flag)
        let store = makeStore(support)
        var outcomes: [AppLock.Outcome] = [.failed, .cancelled, .unavailable, .unlocked]
        let locked = panel(MacWorkspace(store: store, authenticate: { outcomes.removeFirst() }))
        defer { locked.orderOut(nil) }
        for expected in ["Hearth is locked", "Couldn’t unlock Hearth. Try again.",
                         "Unlock cancelled. Try again when you’re ready.",
                         "Mac authentication is unavailable. Try again."] {
            let labels = await waitFor([expected, "Unlock"], in: locked)
            precondition(labels.isDisjoint(with: visible) && store.chats.isEmpty)
            press("Unlock", role: .button, in: locked)
        }
        let unlocked = await waitFor(visible, in: locked)
        precondition(!unlocked.contains("Unlock") && outcomes.isEmpty)

        let hasLegacy = !fixture.history.isEmpty
        precondition(store.chats.count == fixture.messages.count + (hasLegacy ? 1 : 0))
        precondition(Set(store.chats.map(\.id)).count == store.chats.count)
        if hasLegacy {
            let legacy = store.chats[0]
            precondition(legacy.messages.map(\.content) == fixture.history.map(\.content))
            precondition(legacy.messages.map(\.role) == fixture.history.map(\.role))
        }
        for message in fixture.messages {
            let chat = store.chats.first { $0.title == message }!
            precondition(chat.messages.map(\.content) == [message, fixture.replyPrefix + message])
            precondition(chat.messages.map(\.role) == ["user", "assistant"])
            precondition(chat.draft.isEmpty && chat.error == nil)
        }
    }

    static func verifySettings(phase: String, support: URL, reply: String) async throws {
        let toggle = "Lock Hearth with Touch ID"
        let defaults = UserDefaults.standard
        let preferenceFile = support.appendingPathComponent("fixture-app-lock.plist")
        if FileManager.default.fileExists(atPath: preferenceFile.path) {
            let saved = try PropertyListDecoder().decode([String: Bool].self, from: Data(contentsOf: preferenceFile))
            defaults.register(defaults: saved)
        }
        let refusals: [(AppLock.Outcome, String)] = [
            (.failed, "Couldn’t change the app lock. Try again."),
            (.cancelled, "App lock change cancelled."),
            (.unavailable, "Mac authentication is unavailable. Try again."),
        ]
        let changesPreference = phase == "enable" || phase == "disable"
        var outcomes = changesPreference ? refusals.map(\.0) + [.unlocked] : []
        let settings = panel(SettingsContent(available: true, onboarding: false, openConnections: {}, perform: { _ in },
                                             authenticate: {
            precondition(!outcomes.isEmpty, "Unexpected Settings authentication")
            return outcomes.removeFirst()
        }))
        defer { settings.orderOut(nil) }

        if phase == "flag-off" {
            let visible = await waitFor(["Hearth settings", "Uninstall options…"], in: settings)
            precondition(!visible.contains(toggle), "Touch ID switch visible with its flag off")
            precondition(!visible.contains("Passwords…"), "Passwords visible with its flag off")
            return
        }
        let startsEnabled = phase == "disable"
        let visible = await waitFor([toggle], in: settings, toggle: startsEnabled)
        precondition(!visible.contains("Passwords…"), "Passwords visible with its flag unset")
        precondition(defaults.bool(forKey: AppLock.preference) == startsEnabled)

        let store = makeStore(support)
        let screenCenter = NotificationCenter()
        let workspace = panel(MacWorkspace(store: store, authenticate: { .unlocked }, screenLockCenter: screenCenter))
        defer { workspace.orderOut(nil) }
        let workspaceLabels: Set<String> = ["Chat sidebar", "Find in Chats", "Hearth, " + reply]

        func verifyUnlocked() async {
            let visible = await waitFor(workspaceLabels, in: workspace)
            precondition(!visible.contains("Unlock"), "Workspace showed Unlock while unlocked")
        }
        func verifyLockedThenUnlock() async {
            let visible = await waitFor(["Hearth is locked", "Unlock"], in: workspace)
            precondition(visible.isDisjoint(with: workspaceLabels), "Locked workspace exposed chat content")
            press("Unlock", role: .button, in: workspace)
            await verifyUnlocked()
        }

        if startsEnabled { await verifyLockedThenUnlock() } else { await verifyUnlocked() }
        if changesPreference {
            for (_, notice) in refusals {
                press(toggle, role: .checkBox, in: settings)
                _ = await waitFor([notice], in: settings, toggle: startsEnabled)
                precondition(defaults.bool(forKey: AppLock.preference) == startsEnabled, "Refused change was saved")
            }
            press(toggle, role: .checkBox, in: settings)
            _ = await waitFor([toggle], in: settings, toggle: !startsEnabled)
            precondition(outcomes.isEmpty, "Changing Settings skipped authentication")
            let saved = defaults.bool(forKey: AppLock.preference)
            precondition(saved != startsEnabled, "Successful change was not saved")
            if !defaults.synchronize() || FileManager.default.fileExists(atPath: preferenceFile.path) {
                // Sandboxed runners can reject preference writes. Carry the value written by
                // Settings between fixture processes using the isolated profile in that case.
                let data = try PropertyListEncoder().encode([AppLock.preference: saved])
                try data.write(to: preferenceFile, options: .atomic)
            }
        }
        for (center, event) in [
            (NSWorkspace.shared.notificationCenter, NSWorkspace.willSleepNotification),
            (screenCenter, Notification.Name("com.apple.screenIsLocked")),
        ] {
            center.post(name: event, object: nil)
            if phase == "enable" { await verifyLockedThenUnlock() } else { await verifyUnlocked() }
        }
    }
}
""")
    build_workspace(driver, executable, tmp_path / "modules")
    return executable


def copy_app_lock_driver(driver, tmp_path):
    # Keep the same unique preference domain across relaunches, isolated from other tests.
    return shutil.copy2(driver, tmp_path / f"app-lock-check-{uuid.uuid4().hex}")


def run_app_lock_driver(driver, tmp_path, *arguments):
    env = {"HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
           "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    subprocess.run([str(driver), *map(str, arguments)], check=True, timeout=35, env=env)


@pytest.fixture(scope="module")
def privacy_history_mac_runner():
    sandbox = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default) (deny network*)", "/usr/bin/true"],
        capture_output=True, text=True, timeout=5,
    )
    if "sandbox_apply: Operation not permitted" in sandbox.stderr:
        pytest.skip("macOS runner cannot apply Hearth's network-deny profile inside its own sandbox")
    sandbox.check_returncode()


@requires_swift
@pytest.mark.timeout(225)
@pytest.mark.parametrize("dataset_name", [
    "hea746-what-left-your-mac-view",
    "hea818-privacy-history-runner",
])
def test_hea746_what_left_your_mac_view(privacy_history_mac_runner, workspace_host, tmp_path, dataset_name):
    _, binary, _ = workspace_host
    executable = shutil.copy2(binary, tmp_path / "workspace-check")
    dataset = ROOT / "evals/features" / f"{dataset_name}.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    support = tmp_path / "profile"
    support.mkdir()
    log = support / "synthetic-egress.jsonl"
    original = "".join(
        (row if isinstance(row, str) else json.dumps(row)) + "\n"
        for row in case["metadata"]["records"]
    ).encode() + b"\xff\n"
    log.write_bytes(original)
    (support / ".env").write_text(f"HEARTH_EGRESS_LOG={log}\n")
    fixture = tmp_path / "privacy.json"
    fixture.write_text(json.dumps(case["metadata"]))
    venv = support / "venv-nb"
    env = {"HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path),
           "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "TZ": "Etc/GMT+8"}
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)],
                   env=env, check=True, timeout=15)
    site_packages = next(venv.glob("lib/python*/site-packages"))
    (site_packages / "hearth_nb").symlink_to(ROOT / "hearth-nb/src/hearth_nb", target_is_directory=True)
    result = subprocess.run(
        [str(executable), "privacy-history", str(support), str(log), str(fixture), "-AppleLocale", "en_US"],
        env=env, capture_output=True, text=True, timeout=35,
    )
    assert result.returncode == 0, result.stderr
    assert str(log) not in result.stdout + result.stderr
    assert "PermissionError" not in result.stdout + result.stderr


@requires_swift
@pytest.mark.timeout(240)  # Allow the native workspace build from a cold Swift cache.
def test_hea767_activity_opens_and_only_reads_the_local_journal(workspace_host, tmp_path):
    _, binary, _ = workspace_host
    executable = shutil.copy2(binary, tmp_path / "workspace-check")
    dataset = ROOT / "evals/features/hea767-mac-activity-log.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    assert case["name"].startswith("hea767-")
    fixture = case["metadata"]
    env = {"HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path),
           "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    for state in ("populated", "empty"):
        support = tmp_path / state
        journal = support / "data/nb/hearth.db"
        journal.parent.mkdir(parents=True)
        with sqlite3.connect(journal) as db:
            db.execute("""CREATE TABLE action_journal (
                id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, action_type TEXT NOT NULL,
                forward_json TEXT NOT NULL, inverse_json TEXT NOT NULL, created_at TEXT NOT NULL,
                undone_at TEXT, source_message_id TEXT, undoable INTEGER NOT NULL DEFAULT 1
            )""")
            if state == "populated":
                db.executemany(
                    """INSERT INTO action_journal
                       (id, chat_id, action_type, forward_json, inverse_json, created_at)
                       VALUES (?, 'synthetic-chat', ?, ?, ?, ?)""",
                    [(str(index), row["action"], json.dumps(row["forward"]),
                      json.dumps(row.get("inverse", {})), row["at"])
                     for index, row in enumerate(fixture["rows"])],
                )
        db.close()
        before = journal.read_bytes()
        scenario = support / "activity.json"
        scenario.write_text(json.dumps({"spoken": fixture[state], "hidden": fixture["hidden"]}))
        subprocess.run([str(executable), "activity", str(support), str(scenario),
                        "-AppleLocale", "en_US"], env=env, check=True, timeout=30)
        assert journal.read_bytes() == before, f"Opening {state} Activity changed the database"


@requires_swift
@pytest.mark.timeout(290)  # Includes compiling the native workspace driver with a cold Swift cache.
def test_hea825_activity_unavailable_reason(workspace_host, tmp_path):
    _, binary, _ = workspace_host
    executable = shutil.copy2(binary, tmp_path / "workspace-check")
    dataset = ROOT / "evals/features/hea825-activity-unavailable-reason.yaml"
    check_activity_unavailable_reason(executable, dataset, tmp_path)


@requires_swift
@pytest.mark.timeout(325)
def test_hea744_authenticated_app_lock_setting_controls_relaunch_sleep_and_screen_lock(app_lock_driver, tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea744-app-lock-setting.yaml").read_text())["cases"][0]
    run_app_lock_settings_journey(app_lock_driver, tmp_path, case, explicit_enable=True)


def run_app_lock_settings_journey(app_lock_driver, tmp_path, case, *, explicit_enable):
    prompt, reply = case["inputs"]["prompt"], case["metadata"]["mock_reply"]
    history = [{"role": "user", "content": prompt}, {"role": "assistant", "content": reply}]
    support = tmp_path / "profile"
    support.mkdir()
    (support / "local-chat-v3.json").write_text(json.dumps(history))
    executable = copy_app_lock_driver(app_lock_driver, tmp_path)
    lock_flag = "-" + case["metadata"]["flag"]
    enabled_flags = [lock_flag, "YES"] if explicit_enable else []
    for phase in ("flag-off", "enable", "disable", "disabled"):
        phase_flags = [lock_flag, "NO", "-hearth.passwordStore.settings.enabled", "NO"] if phase == "flag-off" else enabled_flags
        run_app_lock_driver(executable, tmp_path, phase, support, reply, *phase_flags)
