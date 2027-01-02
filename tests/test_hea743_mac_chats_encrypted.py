"""Exercise Mac transcript encryption across independent workspace processes."""

import base64
import json
import os
import plistlib
import subprocess
import sys
import uuid

import pytest
import yaml

from test_hea506_mac_workspace import ROOT, build_workspace, requires_swift, stage_workspace_guards

DATASET = ROOT / "evals/features/hea743-mac-chats-encrypted.yaml"
PREFLIGHT = ROOT / "evals/features/hea831-release-chat-key-preflight.yaml"

DRIVER = r"""
import Foundation
import Security

struct Fixture: Decodable {
    let prompt: String
    let reply: String
    let flag: String
}

struct CheckFailure: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

func require(_ condition: Bool, _ message: String) throws {
    if !condition { throw CheckFailure(message) }
}

@main struct EncryptedChatChecks {
    @MainActor static func main() async throws {
        let args = CommandLine.arguments
        let operation = args[1]
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: URL(fileURLWithPath: args[2])))
        let support = URL(fileURLWithPath: args[3], isDirectory: true)
        let guards = URL(fileURLWithPath: args[4], isDirectory: true)
        let python = URL(fileURLWithPath: args[5])
        let keyFile = support.deletingLastPathComponent().appendingPathComponent("fake-keychain")
        let identifier = "FAKE123456.com.hearth.fixture"
        // Persist only the fake Security service's value so a new process has no in-memory key.
        let vault = KeychainVault(system: .init(
            appIdentifier: { identifier },
            add: { item in
                guard item[kSecAttrAccessible as String] as? String == kSecAttrAccessibleWhenUnlockedThisDeviceOnly as String,
                      item[kSecAttrAccessControl as String] == nil,
                      let key = item[kSecValueData as String] as? Data, key.count == 32 else { return errSecParam }
                if operation == "blocked-migration" { return errSecInteractionNotAllowed }
                do { try key.write(to: keyFile, options: .withoutOverwriting); return errSecSuccess }
                catch CocoaError.fileWriteFileExists { return errSecDuplicateItem }
                catch { return errSecIO }
            },
            copy: { query in
                guard query[kSecAttrAccessGroup as String] as? String == identifier,
                      query[kSecAttrService as String] as? String == "com.hearth.app.chat-history",
                      query[kSecAttrSynchronizable as String] as? Bool == false,
                      query[kSecUseDataProtectionKeychain as String] as? Bool == true else { return (errSecParam, nil) }
                if operation == "preflight-denied" { return (errSecInteractionNotAllowed, nil) }
                do { return (errSecSuccess, try Data(contentsOf: keyFile)) }
                catch CocoaError.fileReadNoSuchFile { return (errSecItemNotFound, nil) }
                catch { return (errSecIO, nil) }
            }
        ))
        if ["seal", "migrate", "blocked-migration", "missing-key", "wrong-key",
            "preflight-save", "preflight-reopen", "preflight-denied"].contains(operation) {
            UserDefaults.standard.set(true, forKey: fixture.flag)
        } else if ["reopen", "explicit-off", "inspect-legacy"].contains(operation) {
            UserDefaults.standard.set(false, forKey: fixture.flag)
        } else {
            UserDefaults.standard.removeObject(forKey: fixture.flag)
        }
        UserDefaults.standard.set(true, forKey: WorkspaceChats.archiveFlag)

        let reply = FirstLocalChatMessage(role: "assistant", content: fixture.reply)
        let store = WorkspaceChats(support: support, reply: { _ in reply }, guardRoot: guards,
                                   python: python, runtime: .init(enabled: { false }), vault: vault)
        let first = FirstLocalChatHistory.file(in: support)
        let expected = [fixture.prompt, fixture.reply]
        store.load()

        switch operation {
        case "seal", "preflight-save":
            if operation == "seal" {
                let firstRun = try await FirstLocalChatHistory.save(
                    user: fixture.prompt, reply: reply, to: support, root: guards, python: python, vault: vault)
                try require(firstRun.map(\.content) == expected, "First launch did not save the turn")
            }
            guard let id = store.create() else { throw CheckFailure("Could not create workspace chat") }
            store.setDraft(fixture.prompt, in: id)
            _ = await store.send(in: id)
            try require(store.chats.first?.messages.map(\.content) == expected, "Workspace did not save the turn")

        case "preflight-reopen":
            try require(store.chats.count == 1 && store.chats.first?.messages.map(\.content) == expected
                        && store.chats.first?.readable == true && store.chats.first?.error == nil,
                        "The relaunched workspace did not display the saved turn")

        case "preflight-denied":
            try require(store.chats.count == 1 && store.chats.first?.readable == false
                        && store.chats.first?.error == "Hearth couldn’t read this chat.",
                        "The workspace did not explain that the saved chat was unreadable")

        case "reopen", "inspect-legacy", "migrate":
            try require(store.chats.count == 2 && store.chats.allSatisfy {
                $0.messages.map(\.content) == expected && $0.messages.map(\.role) == ["user", "assistant"]
            }, "Reopening changed the saved messages")
            let hits = MacWorkspace.SearchHit.matches(fixture.reply, in: MacWorkspace.SavedTranscript.readable(in: store.chats))
            try require(Set(hits.map(\.id.chat)) == Set(store.chats.map(\.id)) && hits.allSatisfy {
                $0.content == fixture.reply && $0.isCurrent(in: store.chats)
            }, "Find in Chats did not return the saved replies")
            try require(store.error == nil, "Reopening showed a migration error")
            if operation == "reopen", let chat = store.chats.first(where: { $0.id != support }) {
                store.setDraft(fixture.prompt, in: chat.id)
                _ = await store.send(in: chat.id)
                try require(try FirstLocalChatHistory.read(from: chat.id, vault: vault).map(\.content) == expected + expected,
                            "A save with encryption off did not append a turn")
            }
            if operation != "reopen" {
                try require(store.archivedChats.first?.messages.map(\.content) == expected, "Archived chat was lost")
                let snapshot = [
                    "chatIDs": store.chats.map { $0.id.path },
                    "archivedIDs": store.archivedChats.map { $0.id.path },
                    "hits": hits.map {
                        [$0.id.chat.path, $0.id.offset, $0.title, $0.role, $0.content, $0.excerpt,
                         $0.range.location, $0.range.length] as [Any]
                    },
                ] as [String: Any]
                print(String(decoding: try JSONSerialization.data(withJSONObject: snapshot), as: UTF8.self))
            }

        case "blocked-migration":
            try require(store.chats.first?.messages.map(\.content) == expected, "Original chat was hidden")
            try require(store.error?.contains("couldn’t encrypt") == true && store.error?.contains("originals") == true,
                        "Workspace did not explain the failed migration")

        case "missing-key", "wrong-key", "invalid-record":
            try require(store.chats.first?.readable == false && store.chats.first?.error?.contains("couldn’t read") == true,
                        "Workspace did not explain the unreadable chat")
            let before = try Data(contentsOf: first)
            var refused = false
            do { try FirstLocalChatHistory.write([reply], to: support, vault: vault) }
            catch { refused = true }
            try require(refused, "Direct replacement accepted an unreadable record")
            try require(try Data(contentsOf: first) == before, "Unreadable transcript was replaced")

        case "explicit-off":
            _ = try await FirstLocalChatHistory.save(
                user: fixture.prompt, reply: reply, to: support, root: guards, python: python, vault: vault)
        default:
            throw CheckFailure("Unknown operation")
        }
    }
}
"""


@pytest.fixture(scope="module")
def native_host(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("encrypted-chat-host")
    binary = tmp / "Fixture.app/Contents/MacOS/Fixture"
    binary.parent.mkdir(parents=True)
    (binary.parent.parent / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": f"com.hearth.fixture.{uuid.uuid4().hex}",
        "CFBundleExecutable": binary.name,
        "CFBundlePackageType": "APPL",
    }))
    driver = tmp / "EncryptedChatChecks.swift"
    driver.write_text(DRIVER)
    build_workspace(driver, binary, tmp / "modules")
    return binary, stage_workspace_guards(tmp)


@requires_swift
@pytest.mark.timeout(240)
@pytest.mark.parametrize(("dataset_path", "case_index"), [
    pytest.param(DATASET, 0, id="hea743-seal-and-reopen"),
    pytest.param(DATASET, 1, id="hea743-migrate-archived-chat"),
    pytest.param(DATASET, 2, id="hea743-preserve-original-on-failure"),
    pytest.param(PREFLIGHT, 0, id="hea831-release-chat-key-preflight"),
])
def test_saved_chats_encrypt_and_reopen_safely(native_host, tmp_path, dataset_path, case_index):
    binary, guards = native_host
    dataset = yaml.safe_load(dataset_path.read_text())
    case = dataset["cases"][case_index]
    prompt, reply = case["inputs"]["prompt"], case["metadata"]["mock_reply"]
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({
        "prompt": prompt, "reply": reply, "flag": dataset["cases"][0]["metadata"]["flag"],
    }))
    profile = tmp_path / "profile"
    env = dict(os.environ, HOME=str(tmp_path), CFFIXED_USER_HOME=str(tmp_path),
               XDG_CONFIG_HOME=str(tmp_path), TMPDIR=str(tmp_path))

    def run(operation):
        result = subprocess.run(
            [str(binary), operation, str(fixture), str(profile), str(guards), sys.executable],
            env=env, capture_output=True, text=True, timeout=25,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    first = profile / "local-chat-v3.json"
    key = tmp_path / "fake-keychain"

    def assert_sealed(path):
        saved = path.read_bytes()
        assert prompt.encode() not in saved and reply.encode() not in saved
        envelope = json.loads(saved)
        assert envelope["version"] == 1
        assert envelope["combined"]
        return saved

    if dataset_path == PREFLIGHT:
        run("preflight-save")
        (workspace,) = (profile / "workspace-chats").glob("*/local-chat-v3.json")
        sealed = assert_sealed(workspace)
        run("preflight-reopen")
        assert workspace.read_bytes() == sealed
        run("preflight-denied")
        assert workspace.read_bytes() == sealed
        run("preflight-reopen")  # Restored key access must still open the same chat.
    elif case_index == 0:
        run("explicit-off")
        assert [row["content"] for row in json.loads(first.read_bytes())] == [prompt, reply]
        assert not key.exists()
        first.unlink()  # Start a new first-launch session with the flag enabled.
        run("seal")
        assert_sealed(first)
        (workspace,) = (profile / "workspace-chats").glob("*/local-chat-v3.json")
        before = assert_sealed(workspace)
        run("reopen")
        assert assert_sealed(workspace) != before
    elif case_index == 1:
        run("explicit-off")
        archived = profile / "workspace-chats" / str(uuid.uuid4()) / first.name
        archived.parent.mkdir(parents=True)
        (archived.parent / "workspace-archived").touch()
        archived.write_bytes(first.read_bytes())
        legacy = json.loads(run("inspect-legacy"))
        assert not key.exists()
        for path in (first, archived):
            assert [row["content"] for row in json.loads(path.read_bytes())] == [prompt, reply]
        assert json.loads(run("migrate")) == legacy
        sealed = [(assert_sealed(path), path.stat().st_mtime_ns) for path in (first, archived)]
        assert json.loads(run("migrate")) == legacy
        assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in (first, archived)] == sealed
    else:
        run("explicit-off")
        original = first.read_bytes()
        run("blocked-migration")
        assert first.read_bytes() == original
        first.unlink()
        run("seal")
        sealed = assert_sealed(first)
        real_key = key.read_bytes()
        key.unlink()
        run("missing-key")
        assert not key.exists() and first.read_bytes() == sealed
        (workspace,) = (profile / "workspace-chats").glob("*/local-chat-v3.json")
        workspace_sealed = assert_sealed(workspace)
        wrong_key = bytes([real_key[0] ^ 1]) + real_key[1:]
        key.write_bytes(wrong_key)
        run("wrong-key")
        assert first.read_bytes() == sealed and workspace.read_bytes() == workspace_sealed
        assert key.read_bytes() == wrong_key
        key.write_bytes(real_key)
        damaged = json.loads(sealed)
        combined = bytearray(base64.b64decode(damaged["combined"]))
        combined[-1] ^= 1
        damaged["combined"] = base64.b64encode(combined).decode()
        first.write_text(json.dumps(damaged))
        before = first.read_bytes()
        run("invalid-record")
        assert first.read_bytes() == before
