"""Exercise HEA-506 with isolated storage, a synthetic reply, and no daemon."""

import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "HearthApp"
PROJECT = APP / "Hearth.xcodeproj"
DATASET = ROOT / "evals/features/hea506-salt-cobalt-mac-workspace.yaml"
requires_swift = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required",
)


def build_workspace(driver, binary, modules):
    project_file = PROJECT / "project.pbxproj"
    source_phases = project_file.read_text().split("/* Begin PBXSourcesBuildPhase section */")[1]
    source_names = set(source_phases.split("/* End PBXSourcesBuildPhase section */")[0].split())
    subprocess.run([
        "swiftc", "-swift-version", "5", "-D", "DEBUG", "-whole-module-optimization",
        "-module-cache-path", str(modules), "-o", str(binary),
        str(driver),
        *(str(path) for path in sorted((APP / "Hearth").glob("*.swift"))
          if path.name in source_names and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)


@pytest.fixture(scope="module")
def workspace_guards(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("workspace-guards")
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
    build_workspace(APP / "Verification/WorkspaceChecks.swift", binary, tmp_path / "modules")
    return app, binary, workspace_guards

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
@pytest.mark.timeout(240)
@pytest.mark.parametrize("has_legacy", [True, False], ids=["upgrade", "fresh"])
def test_workspace_reopens_separate_v3_chats_and_matches_palette(workspace_host, workspace_fixture, has_legacy):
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
    for operation in ("seed", "reopen"):
        subprocess.run(
            [str(binary), operation, str(fixture), str(history), str(guards), sys.executable],
            check=True, timeout=25,
        )
        assert not preview.exists()
    assert (legacy.read_bytes() if legacy.exists() else None) == before


@requires_swift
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
def test_early_meeting_check_lives_in_its_own_chat(workspace_host, tmp_path):
    """HEA-509: card, approval, one update per chat, restart, notification target and failures."""
    _, binary, guards = workspace_host
    subprocess.run([str(binary), "early-meeting", str(tmp_path), str(guards), sys.executable], check=True, timeout=60)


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
