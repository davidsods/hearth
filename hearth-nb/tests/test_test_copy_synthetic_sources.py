"""Exercise the test installer and read-only native chat routes with synthetic data."""

from __future__ import annotations

import json
import os
import plistlib
import runpy
import shlex
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "evals/fixtures/mail/hea99-mailbox.json"
TRIP_FIXTURE = ROOT / "evals/fixtures/research/hea360-trip-constraints.json"
TRIP_EVAL = ROOT / "evals/features/hea756-test-copy-synthetic-files.yaml"
PERSONAL_FIXTURE = ROOT / "evals/fixtures/test-copy/hea795-personal-sources.json"
PERSONAL_EVAL = ROOT / "evals/features/hea795-test-copy-synthetic-sources.yaml"
APP = ROOT / "HearthApp"
EVAL = ROOT / "evals/features/hea704-test-copy-synthetic-sources.yaml"

# Run the real chat view offscreen, as in HearthApp/Verification/ComposerReturnChecks.swift.
CHAT_DRIVER = r"""
struct SyntheticChatCheck {
    @MainActor static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch {
                FileHandle.standardError.write(Data("\(error)\n".utf8))
                exit(1)
            }
            exit(0)
        }
        app.run()
    }

    static func wait<T>(_ description: String, until value: () -> T?) async throws -> T {
        let deadline = ContinuousClock.now + .seconds(5)
        repeat {
            if let result = value() { return result }
            try await Task.sleep(for: .milliseconds(30))
        } while ContinuousClock.now < deadline
        throw NSError(domain: description, code: 1)
    }

    // Query this host only, with the main thread free to handle accessibility requests.
    nonisolated static func find(_ label: String, in node: AXUIElement) -> AXUIElement? {
        func read(_ key: String) -> CFTypeRef? {
            var value: CFTypeRef?
            AXUIElementCopyAttributeValue(node, key as CFString, &value)
            return value
        }
        if read("AXDescription") as? String == label ||
            (read("AXValue") as? String)?.contains(label) == true { return node }
        for child in read("AXChildren") as? [AXUIElement] ?? [] {
            if let found = find(label, in: child) { return found }
        }
        return nil
    }

    static func field(in node: NSView) -> NSTextField? {
        if let control = node as? NSTextField, control.isEditable { return control }
        for child in node.subviews {
            if let control = field(in: child) { return control }
        }
        return nil
    }

    static func tryUnchanged(_ url: URL, _ expected: Data) -> Bool {
        (try? Data(contentsOf: url)) == expected
    }

    @MainActor static func verify() async throws {
        let support = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        precondition(SideBySideTest.support.path == support.path,
                     "Test host must use the temporary home")
        let window = NSWindow(contentRect: NSRect(x: -30000, y: -30000, width: 560, height: 520),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.alphaValue = 0
        window.ignoresMouseEvents = true
        let view = NSHostingView(rootView: SideBySideTestChat())
        window.contentView = view
        window.orderBack(nil)
        defer { window.orderOut(nil) }

        func observe(_ label: String) async throws {
            let deadline = ContinuousClock.now + .seconds(5)
            repeat {
                let found = await Task.detached {
                    let host = AXUIElementCreateApplication(getpid())
                    AXUIElementSetMessagingTimeout(host, 0.5)
                    return find(label, in: host) != nil
                }.value
                if found { return }
                try await Task.sleep(for: .milliseconds(30))
            } while ContinuousClock.now < deadline
            throw NSError(domain: label, code: 1)
        }
        let history = support.appendingPathComponent("local-chat-v3.json")
        func turnCount() -> Int {
            guard let data = try? Data(contentsOf: history),
                  let turns = (try? JSONSerialization.jsonObject(with: data)) as? [[String: String]]
            else { return 0 }
            return turns.count
        }
        // Let AppKit lay out the hosted view on its own run loop before querying the editor.
        func ask(_ prompt: String, expecting reply: String, visible: Bool = true) async throws {
            let before = turnCount()
            let field = try await wait("message field") {
                window.contentView.flatMap(Self.field)
            }
            precondition(window.makeFirstResponder(field))
            guard let editor = window.firstResponder as? NSTextView else {
                throw NSError(domain: "message editor", code: 1)
            }
            for letter in prompt {
                editor.keyDown(with: NSEvent.keyEvent(
                    with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                    windowNumber: window.windowNumber, context: nil, characters: String(letter),
                    charactersIgnoringModifiers: String(letter), isARepeat: false, keyCode: 0)!)
            }
            window.sendEvent(NSEvent.keyEvent(
                with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                windowNumber: window.windowNumber, context: nil, characters: "\r",
                charactersIgnoringModifiers: "\r", isARepeat: false, keyCode: 36)!)
            let _ = try await wait("saved reply: " + reply) {
                turnCount() == before + 2 ? true : nil
            }
            if visible { try await observe(reply) }
        }

        if CommandLine.arguments[2] == "--personal" {
            let cases = try JSONDecoder().decode([[String]].self, from: Data(CommandLine.arguments[3].utf8))
            let fm = FileManager.default
            let directory = support.appendingPathComponent("synthetic-personal-sources")
            let fixture = directory.appendingPathComponent("hea795-personal-sources.json")
            for (index, turn) in cases.enumerated() {
                try await ask(turn[0], expecting: turn[2], visible: index == 0)
            }
            let original = try Data(contentsOf: fixture)
            UserDefaults.standard.set(true, forKey: "HearthTestSyntheticPersonalSources")
            for repetition in 0..<5 {
                for (index, turn) in cases.enumerated() {
                    try await ask(turn[0], expecting: turn[1], visible: repetition == 0 && index == 0)
                }
            }

            func refuse() async throws {
                for turn in cases { try await ask(turn[0], expecting: turn[2], visible: false) }
            }
            UserDefaults.standard.set(false, forKey: "HearthTestSyntheticMail")
            try await refuse()
            precondition(tryUnchanged(fixture, original))
            UserDefaults.standard.set(true, forKey: "HearthTestSyntheticMail")

            try fm.removeItem(at: fixture)
            try await refuse()
            precondition(!fm.fileExists(atPath: fixture.path))

            let altered = Data("{}".utf8)
            try altered.write(to: fixture)
            try await refuse()
            precondition(tryUnchanged(fixture, altered))
            try fm.removeItem(at: fixture)

            try original.write(to: fixture)
            try fm.setAttributes([.posixPermissions: 0], ofItemAtPath: fixture.path)
            try await refuse()
            let permissions = try fm.attributesOfItem(atPath: fixture.path)[.posixPermissions] as? NSNumber
            precondition(permissions?.intValue == 0)
            try fm.removeItem(at: fixture)

            let outside = support.appendingPathComponent("other")
            try fm.createDirectory(at: outside, withIntermediateDirectories: false)
            let target = outside.appendingPathComponent(fixture.lastPathComponent)
            try original.write(to: target)
            try fm.createSymbolicLink(at: fixture, withDestinationURL: target)
            try await refuse()
            precondition((try? fm.destinationOfSymbolicLink(atPath: fixture.path)) == target.path)
            try fm.removeItem(at: fixture)

            try fm.linkItem(at: target, to: fixture)
            try await refuse()
            precondition(tryUnchanged(fixture, original))
            try fm.removeItem(at: fixture)

            try fm.removeItem(at: directory)
            try fm.createSymbolicLink(at: directory, withDestinationURL: outside)
            try await refuse()
            precondition((try? fm.destinationOfSymbolicLink(atPath: directory.path)) == outside.path)
            precondition(tryUnchanged(target, original))

            window.contentView = NSHostingView(rootView: SideBySideTestChat())
            try await observe("Hearth: " + cases[0][2])
            return
        }
        if CommandLine.arguments.count > 3 {
            let prompt = CommandLine.arguments[2]
            let available = CommandLine.arguments[3]
            let unavailable = "Files are not connected"
            let fm = FileManager.default
            let directory = support.appendingPathComponent("synthetic-documents")
            let document = directory.appendingPathComponent("hea360-trip-constraints.json")
            try await ask(prompt, expecting: available)
            for _ in 1..<5 { try await ask(prompt, expecting: available, visible: false) }
            let original = try Data(contentsOf: document)

            UserDefaults.standard.set(false, forKey: "HearthTestSyntheticMail")
            try await ask(prompt, expecting: unavailable, visible: false)
            precondition(tryUnchanged(document, original))
            UserDefaults.standard.set(true, forKey: "HearthTestSyntheticMail")

            try fm.removeItem(at: document)
            try await ask(prompt, expecting: unavailable, visible: false)
            precondition(!fm.fileExists(atPath: document.path))

            let altered = Data("{}".utf8)
            try altered.write(to: document)
            try await ask(prompt, expecting: unavailable, visible: false)
            precondition(tryUnchanged(document, altered))
            try fm.removeItem(at: document)

            try original.write(to: document)
            try fm.setAttributes([.posixPermissions: 0], ofItemAtPath: document.path)
            try await ask(prompt, expecting: unavailable, visible: false)
            let permissions = try fm.attributesOfItem(atPath: document.path)[.posixPermissions] as? NSNumber
            precondition(permissions?.intValue == 0)
            try fm.removeItem(at: document)

            let outside = support.appendingPathComponent("other")
            try fm.createDirectory(at: outside, withIntermediateDirectories: false)
            let target = outside.appendingPathComponent(document.lastPathComponent)
            try original.write(to: target)
            try fm.createSymbolicLink(at: document, withDestinationURL: target)
            try await ask(prompt, expecting: unavailable, visible: false)
            precondition((try? fm.destinationOfSymbolicLink(atPath: document.path)) == target.path)
            try fm.removeItem(at: document)

            try fm.linkItem(at: target, to: document)
            try await ask(prompt, expecting: unavailable, visible: false)
            precondition(tryUnchanged(document, original))
            try fm.removeItem(at: document)

            try fm.removeItem(at: directory)
            try fm.createSymbolicLink(at: directory, withDestinationURL: outside)
            try await ask(prompt, expecting: unavailable, visible: false)
            precondition((try? fm.destinationOfSymbolicLink(atPath: directory.path)) == outside.path)
            precondition(tryUnchanged(target, original))

            window.contentView = NSHostingView(rootView: SideBySideTestChat())
            try await observe("Hearth: " + unavailable)
            return
        }
        let first = CommandLine.arguments[2]
        let second = "Show me my latest emails"
        let available = "Samantha Lee <samantha@example.com> — Offsite"
        let unavailable = "Mail is not connected"
        try await ask(first, expecting: available)
        let marker = support.appendingPathComponent("reader-started")
        try FileManager.default.removeItem(at: marker)
        // Use the same persisted preference that the Debug switch changes.
        UserDefaults.standard.set(false, forKey: "HearthTestSyntheticMail")
        try await ask(second, expecting: unavailable)
        precondition(!FileManager.default.fileExists(atPath: marker.path), "Disabled inbox started Python")
        window.contentView = NSHostingView(rootView: SideBySideTestChat())
        try await observe("Hearth: " + unavailable)
    }
}
"""


@pytest.fixture
def recent_inbox_case():
    return yaml.safe_load(EVAL.read_text(encoding="utf-8"))["cases"][0]


def test_installer_seals_synthetic_mailbox_before_signing(tmp_path):
    assert_installer_seals_fixture(tmp_path, FIXTURE)


def test_installer_seals_synthetic_trip_document_before_signing(tmp_path):
    assert_installer_seals_fixture(tmp_path, TRIP_FIXTURE)


def assert_installer_seals_fixture(tmp_path, fixture):
    rig = runpy.run_path(str(ROOT / "tests/test_install_side_by_side_test_app.py"))["Rig"](tmp_path)
    add_installer_fixture(rig, fixture)
    assert_installer_signs_resource(rig, fixture)


def add_installer_fixture(rig, fixture):
    source = rig.origin / fixture.relative_to(ROOT)
    source.parent.mkdir(parents=True)
    source.write_bytes(fixture.read_bytes())
    return rig.commit("Include the synthetic resource")


def assert_installer_signs_resource(rig, fixture):
    resource = f"Contents/Resources/{fixture.name}"
    signer = rig.bin / "codesign"
    signer.write_text(signer.read_text().replace(
        'echo "sign:$(grep',
        f'if [ -f "$target/{resource}" ]; then cp "$target/{resource}" "$HOME/sealed-resource"; fi\n'
        '      echo "sign:$(grep',
        1,
    ))
    result = rig.run()
    assert result.returncode == 0, result.stderr
    assert (rig.home / "sealed-resource").read_bytes() == fixture.read_bytes()
    assert (rig.app / resource).read_bytes() == fixture.read_bytes()


@pytest.mark.parametrize("build_path", ["xcode", "artifact"])
def test_installer_seals_personal_sources_before_signing(tmp_path, build_path):
    installer = runpy.run_path(str(ROOT / "tests/test_install_side_by_side_test_app.py"))
    if build_path == "artifact":
        rig = installer["_artifact_rig"](tmp_path, [(42, "success")])
        revision = add_installer_fixture(rig, PERSONAL_FIXTURE)
        bundle = Path(rig.env["ARTSRC"]) / "Hearth.app/Contents"
        (bundle / "Resources/source-revision.txt").write_text(revision + "\n")
        with (bundle / "MacOS/Hearth").open("a") as binary:
            binary.write(PERSONAL_FIXTURE.name + "\n")
        rig.env["BUILD_RUNS"] = json.dumps([
            {"databaseId": 42, "headSha": revision, "conclusion": "success"}
        ])
    else:
        rig = installer["Rig"](tmp_path)
        add_installer_fixture(rig, PERSONAL_FIXTURE)
        rig.env["LAUNCHER_MARKER"] = "hearth-side-by-side-isolated-launcher-v1 " + PERSONAL_FIXTURE.name
    assert_installer_signs_resource(rig, PERSONAL_FIXTURE)
    installer["_assert_signed_engine"](rig)


@pytest.mark.parametrize("state", ["seeded", "missing", "invalid", "substituted", "linked-file", "linked-directory"])
def test_recent_inbox_reads_only_the_seeded_synthetic_mailbox(tmp_path, state, recent_inbox_case):
    support = tmp_path / "Hearth Test"
    support.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_mail = outside / "mailbox.json"
    outside_mail.write_bytes(FIXTURE.read_bytes())
    mailbox_dir = support / "synthetic-mail"
    mailbox = mailbox_dir / "mailbox.json"
    if state == "linked-directory":
        mailbox_dir.symlink_to(outside, target_is_directory=True)
    else:
        mailbox_dir.mkdir()
        if state == "seeded":
            mailbox.write_bytes(FIXTURE.read_bytes())
        elif state == "invalid":
            mailbox.write_text("{", encoding="utf-8")
        elif state == "substituted":
            mailbox.write_bytes(FIXTURE.read_bytes().replace(b"Q4 deck review", b"Other mailbox"))
        elif state == "linked-file":
            mailbox.symlink_to(outside_mail)

    env = {
        "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "PYTHONPATH": str(ROOT / "hearth-nb/src"), "HEARTH_NB_MAIL_FIXTURE": str(outside_mail),
        "PATH": os.defpath,
    }
    result = subprocess.run(
        [sys.executable, "-B", "-m", "hearth_nb.mail.fixture", "recent-inbox", str(FIXTURE)],
        cwd=support, env=env, capture_output=True, text=True, timeout=10, check=True,
    )
    if state == "seeded":
        assert result.stdout == recent_inbox_case["metadata"]["mock_reply"] + "\n"
        assert result.stdout.startswith("Recent sample inbox messages:\n")
        assert "Samantha Lee <samantha@example.com> — Offsite" in result.stdout
        assert "Sam Chen <sam@example.com> — Q4 deck review" in result.stdout
        assert result.stdout.index("Offsite") < result.stdout.index("Q4 deck review")
        assert mailbox.read_bytes() == FIXTURE.read_bytes()
    else:
        assert result.stdout.strip() == "Mail is not connected"
    assert outside_mail.read_bytes() == FIXTURE.read_bytes()
    assert not (support / "mail_fixture_outbox.json").exists()


@pytest.mark.timeout(240)  # Two Swift builds (100s each) and the sandboxed chat check (25s).
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS SwiftUI and Swift SDK required")
def test_native_inbox_toggle_refuses_without_starting_reader_and_is_excluded_from_production(
    tmp_path, recent_inbox_case,
):
    prompt = recent_inbox_case["inputs"]["prompt"]
    support, production = run_native_chat(tmp_path, prompt)
    assert (support / "synthetic-mail/mailbox.json").read_bytes() == FIXTURE.read_bytes()
    history = json.loads((support / "local-chat-v3.json").read_text())
    assert history == [
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": recent_inbox_case["metadata"]["mock_reply"]},
        {"role": "user", "content": "Show me my latest emails"},
        {"role": "assistant", "content": "Mail is not connected"},
    ]
    assert b"HearthTestSyntheticMail" not in production.read_bytes()


@pytest.mark.timeout(240)  # Two Swift builds and the sandboxed chat check.
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS SwiftUI and Swift SDK required")
def test_native_sample_trip_document_replays_eval_and_refuses_unavailable_files(tmp_path):
    case = yaml.safe_load(TRIP_EVAL.read_text(encoding="utf-8"))["cases"][0]
    prompt, reply = case["inputs"]["prompt"], case["metadata"]["mock_reply"]
    support, production = run_native_chat(tmp_path, prompt, reply)
    assert (support / "other" / TRIP_FIXTURE.name).read_bytes() == TRIP_FIXTURE.read_bytes()
    history = json.loads((support / "local-chat-v3.json").read_text())
    expected = [reply] * 5 + ["Files are not connected"] * 7
    assert history == [
        message for answer in expected
        for message in [{"role": "user", "content": prompt}, {"role": "assistant", "content": answer}]
    ]
    assert TRIP_FIXTURE.name.encode() not in production.read_bytes()
    assert b"Files are not connected" not in production.read_bytes()


@pytest.mark.timeout(420)  # Two Swift builds (180s each) and the sandboxed chat check (45s).
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS SwiftUI and Swift SDK required")
def test_native_personal_sources_replay_eval_and_fail_closed(tmp_path):
    cases = yaml.safe_load(PERSONAL_EVAL.read_text(encoding="utf-8"))["cases"]
    unavailable = ["Calendar is not connected", "Contacts are not connected",
                   "Apple Notes is not connected", "Reminders are not connected"]
    turns = [
        (case["inputs"]["prompt"], case["metadata"]["mock_reply"], refusal)
        for case, refusal in zip(cases, unavailable, strict=True)
    ]
    support, production = run_native_chat(tmp_path, "--personal", json.dumps(turns, ensure_ascii=False))
    history = json.loads((support / "local-chat-v3.json").read_text())
    expected = [
        {"role": role, "content": content}
        for reply_index in [2, *([1] * 5), *([2] * 7)]
        for turn in turns
        for role, content in [("user", turn[0]), ("assistant", turn[reply_index])]
    ]
    assert history == expected
    assert (support / "other" / PERSONAL_FIXTURE.name).read_bytes() == PERSONAL_FIXTURE.read_bytes()
    assert not (support / "reader-started").exists()
    binary = production.read_bytes()
    for marker in ["HearthTestSyntheticPersonalSources", PERSONAL_FIXTURE.name, *unavailable]:
        assert marker.encode() not in binary


def run_native_chat(tmp_path, *prompts):
    bundle_id = f"com.hearth.fixture.{uuid.uuid4().hex}"
    # Foundation abbreviates /private/var and /private/tmp to symlinks that the container guard rejects.
    temporary_root = tmp_path.resolve()
    if temporary_root.is_relative_to("/private"):
        temporary_root = Path("/System/Volumes/Data") / temporary_root.relative_to("/")
    home = temporary_root / "Library/Containers" / bundle_id / "Data"
    home.mkdir(parents=True)
    app = tmp_path / "HearthInboxFixture.app/Contents"
    binary = app / "MacOS/Hearth"
    binary.parent.mkdir(parents=True)
    (app / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": bundle_id, "CFBundleExecutable": binary.name, "CFBundlePackageType": "APPL",
        "HearthSideBySideTest": True,
    }))
    resources = app / "Resources"
    arch = os.uname().machine
    python = resources / f"hearth-nb/python-{arch}/bin/python3"
    python.parent.mkdir(parents=True)
    for fixture in (FIXTURE, TRIP_FIXTURE, PERSONAL_FIXTURE):
        (resources / fixture.name).write_bytes(fixture.read_bytes())
    bootstrap = (
        f"import runpy, sys; sys.path.insert(0, {str(ROOT / 'hearth-nb/src')!r}); "
        "runpy.run_module('hearth_nb.mail.fixture', run_name='__main__', alter_sys=True)"
    )
    python.write_text(
        f'#!/bin/sh\n: > reader-started\nexec {shlex.quote(sys.executable)} -I -B -c {shlex.quote(bootstrap)} "$5" "$6"\n'
    )
    python.chmod(0o700)
    project = APP / "Hearth.xcodeproj/project.pbxproj"
    source_phase = project.read_text().split("/* Begin PBXSourcesBuildPhase section */")[1]
    source_names = set(source_phase.split("/* End PBXSourcesBuildPhase section */")[0].split())
    launcher = APP / "Hearth/HearthApp.swift"
    driver = tmp_path / "SyntheticChatCheck.swift"
    # The scratch launcher hosts the real private chat view without registering an app on the desktop.
    source = launcher.read_text().replace("com.hearth.app.sidebyside-test", bundle_id, 1)
    source = source.replace("@main\nenum HearthLauncher", "@main @MainActor\nenum HearthLauncher", 1)
    driver.write_text(source.replace("SideBySideTestApp.main()", "SyntheticChatCheck.main()", 1) + CHAT_DRIVER)
    swift = [
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-target", f"{arch}-apple-macosx15.0", "-module-cache-path", str(tmp_path / "modules"),
        *(str(path) for path in sorted((APP / "Hearth").glob("*.swift"))
          if path.name in source_names and path != launcher),
    ]
    build_timeout = 180 if prompts[0] == "--personal" else 100
    subprocess.run([*swift, "-D", "HEARTH_SIDE_BY_SIDE_TEST", str(driver), "-o", str(binary)],
                   check=True, timeout=build_timeout, cwd=tmp_path)
    support = home / "Library/Application Support/Hearth Test"
    profile = '(version 1)(allow default)(deny network-outbound (remote ip "*:*"))(deny appleevent-send)'
    result = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", profile, str(binary), str(support), *prompts],
        env={"HOME": str(home), "CFFIXED_USER_HOME": str(home), "XDG_CONFIG_HOME": str(home),
             "PATH": os.defpath, "APP_SANDBOX_CONTAINER_ID": bundle_id},
        cwd=tmp_path, timeout=45 if prompts[0] == "--personal" else 25, text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    production = tmp_path / "Hearth"
    subprocess.run([*swift, str(launcher), "-o", str(production)], check=True, timeout=build_timeout, cwd=tmp_path)
    return support, production
