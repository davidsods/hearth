"""Drive native chat deletion with synthetic transcripts and the real local check helper."""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import yaml

from test_hea506_mac_workspace import ROOT, build_workspace, requires_swift

NB = ROOT / "hearth-nb" / "src"


def isolated_env(root, support):
    return {
        "PATH": os.defpath,
        "HOME": str(root),
        "CFFIXED_USER_HOME": str(root),
        "XDG_CONFIG_HOME": str(root),
        "HEARTH_DATA_DIR": str(support / "data"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
        "HEARTH_NB_MAC_CHECKS_ENABLED": "1",
        "PYTHONPATH": str(NB),
    }


def seed_checks(env, other, text):
    subprocess.run(
        [sys.executable, "-c", """
import os, sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from hearth_nb.mac_checks import Check, CheckStore

now = datetime.now(ZoneInfo("UTC"))
day = now.date().isoformat()
store = CheckStore(Path(os.environ["HEARTH_DATA_DIR"]))
for key in sys.argv[1:-1]:
    check = Check(key, "on", "19:00", "09:00", "fixture", "Fixture calendar", next_day=day)
    store.save(check)
    store.finish(check, replace(check, done_day=day), sys.argv[-1], now.timestamp(), [])
store.publish(now)
""", "first", other, text],
        env=env, check=True, timeout=15,
    )


def test_delete_chat_check_helper_drops_saved_and_late_updates(tmp_path):
    other = str(uuid.uuid4())
    env = isolated_env(tmp_path, tmp_path)
    seed_checks(env, other, "Fixture update")
    result = subprocess.run(
        [sys.executable, "-c", """
import json, os, subprocess, sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from hearth_nb.mac_checks import CheckStore, SNAPSHOT

data = Path(os.environ["HEARTH_DATA_DIR"])
store = CheckStore(data)
in_flight = store.get("first")
result = subprocess.run(
    [sys.executable, "-m", "hearth_nb", "mac-check"],
    input=json.dumps({"action": "delete_chat", "chat": "first"}),
    text=True, capture_output=True, timeout=10,
)
assert result.returncode == 0, result.stderr
now = datetime.now(ZoneInfo("UTC"))
store.finish(in_flight, replace(in_flight, note="Late result"), "Late update", now.timestamp(), [])
store.publish(now)
assert store.get("first") is None
snapshot = json.loads((data / SNAPSHOT).read_text())
assert [check["chat"] for check in snapshot["checks"]] == [sys.argv[1]]
assert [(row["chat"], row["text"]) for row in snapshot["updates"]] == [(sys.argv[1], "Fixture update")]
""", other],
        env=env, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


@requires_swift
def test_delete_chat_confirms_cancels_and_retries_across_relaunch(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea689-mac-delete-chat.yaml").read_text())["cases"][0]
    title, metadata = case["inputs"]["prompt"], case["metadata"]
    support = tmp_path / "support"
    other = str(uuid.uuid4()).upper()
    for folder, text in [
        (support, title),
        (support / "workspace-chats" / other, metadata["other_chat"]),
    ]:
        folder.mkdir(parents=True)
        (folder / "local-chat-v3.json").write_text(json.dumps([{"role": "user", "content": text}]))
    shared = support / "settings.json"
    shared.write_text('{"fixture":true}')
    env = isolated_env(tmp_path, support)
    seed_checks(env, other, metadata["check_update"])

    source = tmp_path / "MacDeleteChat.swift"
    source.write_text(SWIFT_CHECKS)
    binary = tmp_path / "delete-chat"
    build_workspace(source, binary, tmp_path / "modules")
    subprocess.run(
        [str(binary), str(support), sys.executable, title, metadata["search_query"], other],
        env=env, check=True, timeout=30,
    )
    assert shared.read_text() == '{"fixture":true}'
    assert not (support / "local-chat-v3.json").exists()
    assert json.loads((support / "workspace-chats" / other / "local-chat-v3.json").read_text()) == [
        {"role": "user", "content": metadata["other_chat"]},
    ]


SWIFT_CHECKS = r"""
import Foundation

@main @MainActor
struct MacDeleteChat {
    static func main() async throws {
        let args = CommandLine.arguments
        let support = URL(fileURLWithPath: args[1], isDirectory: true)
        let python = URL(fileURLWithPath: args[2])
        let title = args[3], query = args[4], otherKey = args[5]
        let defaults = UserDefaults.standard
        defaults.removeObject(forKey: WorkspaceChats.deleteFlag)
        let disabled = WorkspaceChats(support: support)
        disabled.load()
        precondition(disabled.requestDelete(support, chatTitle: title) == nil)

        defaults.set(true, forKey: WorkspaceChats.deleteFlag)
        defer { defaults.removeObject(forKey: WorkspaceChats.deleteFlag) }
        let runtime = MacChecks.Runtime(enabled: { true }, run: { payload in
            let output = try await MacChecks.output(
                executable: python, arguments: ["-m", "hearth_nb", "mac-check"],
                environment: ProcessInfo.processInfo.environment, directory: support,
                input: JSONEncoder().encode(payload))
            return try JSONDecoder().decode([String: String].self, from: output)["reply"]!
        })
        let store = WorkspaceChats(support: support, runtime: runtime)
        store.load()
        let other = store.chats.first { $0.id.lastPathComponent == otherKey }!.id
        func hits(_ workspace: WorkspaceChats) -> Set<URL> {
            Set(MacWorkspace.SearchHit.matches(query, in: MacWorkspace.SavedTranscript.readable(in: workspace.chats))
                .map { $0.id.chat })
        }
        let file = FirstLocalChatHistory.file(in: support)
        let snapshot = support.appendingPathComponent("data/mac-checks.json")
        let historyBefore = try Data(contentsOf: file)
        let checksBefore = try Data(contentsOf: snapshot)
        let confirmation = store.requestDelete(support, chatTitle: title)!
        precondition(confirmation.message.contains(title) && confirmation.message.contains("permanently"))
        precondition(confirmation.message.contains("check will be stopped and removed"))
        let canceled = await confirmation.respond(false)
        precondition(!canceled && hits(store) == [support, other])
        let historyAfterCancel = try Data(contentsOf: file)
        let checksAfterCancel = try Data(contentsOf: snapshot)
        precondition(historyAfterCancel == historyBefore && checksAfterCancel == checksBefore)

        // A directory at a legacy file path simulates a removal failure even when tests run as root.
        let obstruction = support.appendingPathComponent("local-chat-v2.json")
        try FileManager.default.createDirectory(at: obstruction, withIntermediateDirectories: false)
        let failed = await store.requestDelete(support, chatTitle: title)!.respond(true)
        precondition(!failed && store.error?.contains("check cleanup finished") == true)
        precondition(hits(store) == [support, other])
        let historyAfterFailure = try Data(contentsOf: file)
        precondition(historyAfterFailure == historyBefore && store.savedCheck(in: support) == nil)
        let interrupted = WorkspaceChats(support: support, runtime: runtime)
        interrupted.load()
        precondition(hits(interrupted) == [support, other])
        try FileManager.default.removeItem(at: obstruction)
        let retried = await interrupted.requestDelete(support, chatTitle: title)!.respond(true)
        precondition(retried && interrupted.error == nil && hits(interrupted) == [other])

        let reloaded = WorkspaceChats(support: support, runtime: runtime)
        reloaded.load()
        precondition(hits(reloaded) == [other] && reloaded.chats.map { $0.id } == [other])
        let saved = MacChecks.load(in: support)!
        precondition(saved.checks.map { $0.chat } == [otherKey] && saved.updates.map { $0.chat } == [otherKey])
    }
}
"""
