"""Run the native Passwords Settings journey with synthetic Keychain responses."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.timeout(115)
@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"),
    reason="The Settings harness needs AppKit, SwiftUI, and the macOS Security SDK.",
)
def test_password_settings_manage_local_login(tmp_path):
    app = ROOT / "HearthApp"
    case = yaml.safe_load((ROOT / "evals/features/hea753-password-store-settings.yaml").read_text())["cases"][0]
    binary = tmp_path / "password-settings"
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "CFFIXED_USER_HOME": str(home), "XDG_CONFIG_HOME": str(home),
           "TMPDIR": str(home), "PATH": "/usr/bin:/bin"}
    driver = tmp_path / "PasswordSettingsChecks.swift"
    driver.write_text(r"""
import LocalAuthentication
import Security
import SwiftUI

// The Passwords route uses the real Settings view. Disable unrelated app actions.
final class AppState: ObservableObject {
    let canOpenWorkspace = true
    let showOnboarding = false
    func startDaemon() { fatalError() }
    func stopDaemon() { fatalError() }
    func runDoctor() async { fatalError() }
    func revealLogs() { fatalError() }
    func revealEnv() { fatalError() }
    func openSetupWizard() { fatalError() }
    func runUninstallKeepData() async { fatalError() }
    func runRemoveEverything() async { fatalError() }
}

enum HearthAppNavigation {
    static func openHearthSettings() { fatalError() }
}

extension Notification.Name {
    static let hearthOpenWorkspace = Self("hearthOpenWorkspace")
}

// AppLock also defines a workspace screen that the Settings journey never mounts.
enum WorkspacePalette {
    static let salt = Color.white
    static let ink = Color.black
    static let cobalt = Color.blue
}

@main @MainActor
enum PasswordSettingsChecks {
    struct Fixture: Decodable {
        let flag, site, username, password: String
    }

    static func main() throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let panel = NSWindow(contentRect: NSRect(x: -30000, y: -30000, width: 560, height: 440),
                            styleMask: [.titled], backing: .buffered, defer: false)
        var items: [String: [String: Any]] = [:]
        var contexts: [LAContext] = []
        var approvedContext: LAContext?
        var authorization: OSStatus = errSecSuccess
        var vault = KeychainVault.System()
        let group = "TESTTEAM.com.hearth.app"

        func checkScope(_ query: [String: Any]) {
            precondition(query[kSecClass as String] as? String == kSecClassGenericPassword as String)
            precondition(query[kSecAttrAccessGroup as String] as? String == group)
            precondition(query[kSecUseDataProtectionKeychain as String] as? Bool == true)
            precondition(query[kSecAttrSynchronizable as String] as? Bool == false)
        }

        vault.appIdentifier = { group }
        vault.add = { item in
            checkScope(item)
            let acl = SecAccessControlCreateWithFlags(nil, kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
                                                     .userPresence, nil)!
            precondition(CFEqual(acl, item[kSecAttrAccessControl as String] as CFTypeRef))
            precondition(item[kSecValueData as String] as? Data == Data(fixture.password.utf8))
            let id = item[kSecAttrAccount as String] as! String
            items[id] = item
            return errSecSuccess
        }
        vault.copy = { query in
            checkScope(query)
            guard let id = query[kSecAttrAccount as String] as? String else {
                precondition(query[kSecReturnData as String] == nil, "Listing must never fetch a password")
                precondition(query[kSecReturnAttributes as String] as? Bool == true)
                guard !items.isEmpty else { return (errSecItemNotFound, nil) }
                return (errSecSuccess, items.values.map { item in
                    item.filter { $0.key != kSecValueData as String }
                })
            }
            let context = query[kSecUseAuthenticationContext as String] as! LAContext
            precondition(context.touchIDAuthenticationAllowableReuseDuration == 0)
            precondition(!contexts.contains { $0 === context }, "Each protected action needs fresh authorization")
            contexts.append(context)
            approvedContext = nil
            guard authorization == errSecSuccess else { return (authorization, nil) }
            guard let item = items[id] else { return (errSecItemNotFound, nil) }
            precondition(query[kSecAttrService as String] as? String == item[kSecAttrService as String] as? String)
            precondition(query[kSecReturnData as String] as? Bool == true)
            approvedContext = context
            return (errSecSuccess, item[kSecValueData as String])
        }
        vault.delete = { query in
            checkScope(query)
            guard let id = query[kSecAttrAccount as String] as? String, let item = items[id] else {
                return errSecItemNotFound
            }
            precondition(query[kSecAttrService as String] as? String == item[kSecAttrService as String] as? String)
            guard let approvedContext else { preconditionFailure("Deletion requires item authorization") }
            precondition(query[kSecUseAuthenticationContext as String] as? LAContext === approvedContext)
            items.removeValue(forKey: id)
            return errSecSuccess
        }

        let suite = "hearth.password-settings-test.\(UUID())"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.set(false, forKey: AppLock.flag)
        defaults.set(false, forKey: fixture.flag)
        let content = SettingsContent(available: true, onboarding: false, openConnections: {},
                                      perform: { _ in }, passwordVault: KeychainVault(system: vault))
        let view = NSHostingView(rootView: content.defaultAppStorage(defaults))
        panel.contentView = view
        panel.alphaValue = 0
        panel.makeKeyAndOrderFront(nil)

        func controls<T>(_ type: T.Type, in node: NSView) -> [T] {
            (node as? T).map { [$0] } ?? node.subviews.flatMap { controls(type, in: $0) }
        }
        func ordered<T: NSView>(_ controls: [T]) -> [T] {
            controls.sorted {
                let first = $0.convert($0.bounds, to: nil)
                let second = $1.convert($1.bounds, to: nil)
                if abs(first.midY - second.midY) < 2 { return first.midX < second.midX }
                return first.midY > second.midY
            }
        }
        func buttons() -> [NSButton] {
            ordered(controls(NSButton.self, in: view).filter { !$0.isHiddenOrHasHiddenAncestor })
        }
        func formFields() -> [NSTextField] {
            ordered(controls(NSTextField.self, in: view).filter(\.isEditable))
        }
        func showingLogin() -> Bool {
            let current = buttons()
            return current.count == 4 && current[3].convert(current[3].bounds, to: nil).midX > view.bounds.midX
        }
        func wait(_ description: String, for condition: () -> Bool) async throws {
            let clock = ContinuousClock()
            let deadline = clock.now.advanced(by: .seconds(3))
            while !condition() && clock.now < deadline { try await Task.sleep(for: .milliseconds(20)) }
            precondition(condition(), description)
        }
        func press(_ index: Int, among count: Int, _ description: String) async throws {
            try await wait(description) {
                let current = buttons()
                return current.count == count && current[index].isEnabled
            }
            buttons()[index].performClick(nil)
        }
        func enter(_ value: String, into field: NSTextField) {
            precondition(panel.makeFirstResponder(field), "Could not focus the field")
            let editor = field.currentEditor()!
            editor.insertText(value)
            precondition(panel.makeFirstResponder(nil), "Could not finish editing the field")
        }
        Task { @MainActor in
            do {
                try await wait("Settings must render with just the existing routes") { buttons().count == 3 }
                defaults.set(true, forKey: fixture.flag)
                try await press(3, among: 4, "Enabled Settings must offer Passwords")
                try await press(1, among: 2, "Passwords must offer Add Login")
                try await wait("Add Login must offer three fields") {
                    formFields().count == 3
                }
                let fields = formFields()
                precondition(fields[2] is NSSecureTextField || fields[2].cell is NSSecureTextFieldCell)
                enter(fixture.site, into: fields[0])
                enter(fixture.username, into: fields[1])
                enter(fixture.password, into: fields[2])
                try await press(2, among: 3, "Save Login must accept the filled form")
                try await wait("Saved login must have Reveal and Delete actions") { showingLogin() }
                let savedID = items.keys.first!
                let stored = KeychainVault(system: vault)
                let logins = try stored.savedLogins()
                precondition(logins.count == 1 && logins[0].site == fixture.site && logins[0].username == fixture.username)
                precondition(contexts.isEmpty)
                try await press(1, among: 4, "Open a fresh Add Login form after saving")
                try await wait("Fresh form must render") { formFields().count == 3 }
                precondition(formFields().allSatisfy { $0.stringValue.isEmpty }, "Closing the form must clear its fields")
                try await press(1, among: 3, "Cancel the empty form")
                try await wait("Cancelled form must return to the login list") { showingLogin() }
                try await press(0, among: 4, "Return to Settings")
                try await wait("Settings menu must replace the login list") { buttons().count == 4 && !showingLogin() }
                try await press(3, among: 4, "Reopen Passwords")
                try await wait("Saved login actions must return after reopening") { showingLogin() }
                precondition(contexts.isEmpty)

                authorization = errSecUserCanceled
                try await press(2, among: 4, "Request a reveal")
                try await wait("Cancelled reveal must leave the login list available") {
                    buttons().count == 4 && buttons()[2].isEnabled && contexts.count == 1
                }
                precondition(items[savedID] != nil)
                authorization = errSecSuccess
                try await press(2, among: 4, "Authorize reveal")
                try await press(1, among: 2, "Authorized reveal must open a closeable password view")
                try await wait("Closing reveal must return to the list") { showingLogin() }
                authorization = errSecAuthFailed
                try await press(3, among: 4, "Request deletion")
                try await wait("Denied deletion must leave the login list available") {
                    buttons().count == 4 && buttons()[3].isEnabled && contexts.count == 3
                }
                precondition(items[savedID] != nil)
                authorization = errSecSuccess
                try await press(3, among: 4, "Authorize deletion")
                try await wait("Deleted login must lose its row actions") { buttons().count == 2 && items.isEmpty }
                try await press(0, among: 2, "Return to Settings after deletion")
                try await press(3, among: 4, "Reopen Passwords after deletion")
                try await wait("Deleted login must stay gone after reopening") { buttons().count == 2 }
                let remaining = try stored.savedLogins()
                precondition(remaining.isEmpty && contexts.count == 4)
                defaults.removePersistentDomain(forName: suite)
                panel.orderOut(nil)
                exit(0)
            } catch { fatalError("Settings check failed: \(error)") }
        }
        app.run()
    }
}
""")
    subprocess.run(
        ["swiftc", "-swift-version", "5", "-whole-module-optimization",
         "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary), str(driver),
         str(app / "Hearth/AppLock.swift"),
         str(app / "Hearth/HearthSettingsView.swift"),
         str(app / "Hearth/KeychainVault.swift"),
         str(app / "Hearth/StatusMenuModel.swift")],
        check=True, timeout=90, env=env,
    )
    result = subprocess.run([str(binary)], input=json.dumps(case["metadata"]), text=True,
                            capture_output=True, timeout=20, env=env)
    assert result.returncode == 0, result.stderr
    assert case["metadata"]["password"] not in result.stdout + result.stderr
