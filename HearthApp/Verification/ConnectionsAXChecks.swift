import AppKit
import SwiftUI

@main @MainActor
struct ConnectionsAXChecks {
    struct Fixture: Decodable {
        let title, reply: String
        let mixed, fallback, connect: [String]?
    }

    struct NoService: LaunchctlRunning {
        func capture(executable: String, arguments: [String]) throws -> String { "" }
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("AX check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    // Ask AX for this process only. Leave the main thread free to service the request.
    nonisolated static func inspect() -> [String] {
        var texts: [String] = []
        func visit(_ element: AXUIElement) {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            let role = attribute("AXRole") as? String
            let label = attribute("AXDescription") as? String ?? ""
            if role == "AXStaticText" {
                let value = attribute("AXValue") as? String ?? ""
                texts.append(label + "=" + value)
            }
            if role == "AXButton" || role == "AXLink" {
                let actions = { () -> CFArray? in
                    var names: CFArray?
                    AXUIElementCopyActionNames(element, &names)
                    return names
                }() as? [String] ?? []
                texts.append("\(role!):" + (label.isEmpty ? attribute("AXTitle") as? String ?? "" : label) +
                             (actions.contains("AXPress") ? "" : " (no press)"))
            }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                visit(child)
            }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return texts
    }

    // Press a native button by its VoiceOver label through AppKit's accessibility action, as VoiceOver and keyboard users do.
    // SwiftUI's nodes only implement the informal accessibility methods, so read them by name.
    static func press(_ label: String, role: NSAccessibility.Role = .button, in node: NSObject) -> Bool {
        if node.value(forKey: "accessibilityRole") as? String == role.rawValue,
           node.value(forKey: "accessibilityLabel") as? String == label {
            _ = node.perform(NSSelectorFromString("accessibilityPerformPress"))
            return true
        }
        return (node.value(forKey: "accessibilityChildren") as? [NSObject] ?? []).contains { press(label, role: role, in: $0) }
    }

    static func find(_ label: String, role: NSAccessibility.Role = .button, in node: NSObject) -> NSObject? {
        if node.value(forKey: "accessibilityRole") as? String == role.rawValue,
           node.value(forKey: "accessibilityLabel") as? String == label { return node }
        for child in node.value(forKey: "accessibilityChildren") as? [NSObject] ?? [] {
            if let found = find(label, role: role, in: child) { return found }
        }
        return nil
    }

    static func verify() async throws {
        DaemonManager.launchctlRunner = NoService()
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        // Connect phases are separate launches that share one support folder.
        let phase = CommandLine.arguments.count > 2 ? CommandLine.arguments[2] : "first"
        let support = root.appendingPathComponent(fixture.connect == nil ? UUID().uuidString : "hea604-support")
        try FirstLocalChatHistory.write([.init(role: "user", content: fixture.title),
                                         .init(role: "assistant", content: fixture.reply)], to: support)
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                   guardRoot: nil, python: root, runtime: .init(enabled: { false }))
        var reads: [FirstLaunchConnection] = []
        var simulated: [FirstLaunchConnection: FirstLaunchOutcome] = [:]
        var pauseEmail = false
        var resumeEmail: CheckedContinuation<Void, Never>?
        var requests: [FirstLaunchConnection] = []
        var granting: FirstLaunchOutcome?
        var pauseRequest = false
        var resumeRequest: CheckedContinuation<Void, Never>?
        var opened: [URL] = []
        func makeView() -> NSHostingView<AnyView> {
            NSHostingView(rootView: AnyView(MacWorkspace(store: store) { service, request in
                if request {
                    // Only the Connect button may ask macOS; the answer persists like a real grant.
                    precondition(granting != nil && service == .notifications, "Inspecting Connections must never request access")
                    requests.append(service)
                    if pauseRequest { await withCheckedContinuation { resumeRequest = $0 } }
                    simulated[service] = granting
                    return granting!
                }
                reads.append(service)
                if service == .email && pauseEmail {
                    await withCheckedContinuation { resumeEmail = $0 }
                }
                return simulated[service] ?? .pending
            }.environment(\.openURL, OpenURLAction { opened.append($0); return .handled })))
        }
        var view = makeView()
        // A normal window, like the workspace, so keyboard navigation matches the app.
        let window = NSWindow(contentRect: NSRect(x: -30000, y: -30000, width: 760, height: 480),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.ignoresMouseEvents = true
        window.alphaValue = 0
        window.contentView = view
        window.orderBack(nil)
        defer { window.orderOut(nil) }
        func settle() async throws {
            try await Task.sleep(for: .milliseconds(450))
            view.layoutSubtreeIfNeeded()
        }
        try await settle()
        func buttons(_ node: NSView) -> [NSButton] {
            if let button = node as? NSButton { return [button] }
            return node.subviews.flatMap { buttons($0) }
        }
        let names = ["Calendar", "Email", "Files", "Notifications"]
        func check(_ statuses: [String]) async {
            let texts = await Task.detached { inspect() }.value
            let rows = texts.filter { text in names.contains { text.hasPrefix($0 + "=") } }
            let expected = zip(names, statuses).map { $0 + "=" + $1 }
            precondition(rows == expected, "Unexpected AX rows: \(texts)")
            print("AX rows", rows)
        }
        func navigate(connections: Bool) async throws {
            // The release fixture has New Chat, one seeded chat, and Connections in the rail.
            // The sidebar header also has a narrow icon button; the rail rows are the wide ones.
            let rail = buttons(view).filter { let frame = $0.convert($0.bounds, to: nil); return frame.maxX < 206 && frame.width > 100 }
            precondition(rail.count == 3)
            reads.removeAll()
            rail[connections ? 2 : 1].performClick(nil)
            try await settle()
        }
        if let connect = fixture.connect {
            // connect: Disconnected and Connected row values, denial and cancellation guidance.
            precondition(connect.count == 4, "Missing expected Connect rows")
            let (off, on, denial, cancelled) = (connect[0], connect[1], connect[2], connect[3])
            simulated = [.calendar: .denied, .email: .denied, .notifications: .pending]
            let data = HearthPaths.shared.dataDirectory.resolvingSymlinksInPath()
            precondition(data.path.hasPrefix(root.resolvingSymlinksInPath().path + "/"))
            try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
            let defaults = UserDefaults(suiteName: "hea604-\(UUID())")!
            defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true,
                                         HearthEngineStore.userDefaultsKey: "nb"])
            DaemonManager.preferences = defaults
            let fake = FakeLaunchctlRunner()
            fake.responses["gui/\(getuid())/com.hearth.nb"] = "pid = 42"
            DaemonManager.launchctlRunner = fake
            func writeMarker(_ pid: String) throws {
                try JSONEncoder().encode([pid, data.appendingPathComponent("fictional.sqlite").path])
                    .write(to: data.appendingPathComponent("connection-scopes-runtime.json"), options: .atomic)
            }
            func texts() async -> [String] { await Task.detached { inspect() }.value }
            func expect(_ what: String, _ wanted: [String] = [], absent: [String] = []) async throws {
                var seen: [String] = []
                for _ in 0..<12 {
                    try await settle()
                    seen = await texts()
                    if wanted.allSatisfy({ w in seen.contains { $0.contains(w) } }) &&
                        absent.allSatisfy({ a in !seen.contains { $0.contains(a) } }) { print("AX ok", what); return }
                }
                preconditionFailure("\(what): wanted \(wanted) without \(absent), saw \(seen)")
            }
            func saved() -> Bool { ConnectionScopes.load(in: support).notifications }
            let connectButton = "AXButton:Connect Notifications"
            let settingsLink = "Open Notifications in System Settings"
            func press() async throws {
                precondition(Self.press("Connect Notifications", in: view), "Connect press failed")
                try await settle()
            }
            // Real input through the window's event path, not the accessibility action.
            func send(_ event: NSEvent?) { if let event { window.sendEvent(event) } }
            func click() async throws {
                guard let node = Self.find("Connect Notifications", in: view),
                      let frame = node.value(forKey: "accessibilityFrame") as? NSRect else { preconditionFailure("No Connect button to click") }
                let point = window.convertPoint(fromScreen: NSPoint(x: frame.midX, y: frame.midY))
                // mouseDown tracks until mouseUp. Sending mouseUp afterwards never returns, so queue it first.
                let up = NSEvent.mouseEvent(with: .leftMouseUp, location: point, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                            windowNumber: window.windowNumber, context: nil, eventNumber: 0, clickCount: 1, pressure: 1)
                if let up { NSApp.postEvent(up, atStart: false) }
                send(NSEvent.mouseEvent(with: .leftMouseDown, location: point, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                        windowNumber: window.windowNumber, context: nil, eventNumber: 0, clickCount: 1, pressure: 1))
                try await settle()
            }
            func key(_ characters: String, code: UInt16) {
                for down in [true, false] {
                    send(NSEvent.keyEvent(with: down ? .keyDown : .keyUp, location: .zero, modifierFlags: [],
                                          timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                                          context: nil, characters: characters, charactersIgnoringModifiers: characters,
                                          isARepeat: false, keyCode: code))
                }
            }
            // Reach the rendered Connect button the way a keyboard-only user does: Tab through the key loop, then press Space.
            func keyboard() async throws {
                window.makeKeyAndOrderFront(nil)
                guard let node = Self.find("Connect Notifications", in: view),
                      let target = node.value(forKey: "accessibilityFrame") as? NSRect else {
                    preconditionFailure("No Connect button for keyboard")
                }
                _ = window.makeFirstResponder(nil)
                var tabs = 0
                while tabs < 12 {
                    let nodeNow = Self.find("Connect Notifications", in: view)
                    if nodeNow?.value(forKey: "accessibilityFocused") as? Bool == true { break }
                    key("\t", code: 48)
                    tabs += 1
                }
                precondition(Self.find("Connect Notifications", in: view)?.value(forKey: "accessibilityFocused") as? Bool == true, "Tab never reached Connect Notifications in " + String(tabs) + " presses")
                try await settle()
                func findButton(_ v: NSView) -> NSView? {
                    if v.acceptsFirstResponder {
                        let screen = window.convertToScreen(v.convert(v.bounds, to: nil))
                        if screen.insetBy(dx: -1, dy: -1).contains(target) { return v }
                    }
                    for c in v.subviews { if let found = findButton(c) { return found } }
                    return nil
                }
                if let button = findButton(view) { _ = window.makeFirstResponder(button) }
                key(" ", code: 49)
                try await settle()
            }

            // The flag lives in this binary's defaults domain; never leave it set.
            UserDefaults.standard.removeObject(forKey: MacWorkspace.connectNotificationsFlag)
            defer { UserDefaults.standard.removeObject(forKey: MacWorkspace.connectNotificationsFlag) }
            // Later launches reuse this support folder. Only the synthetic permission is seeded before opening Connections.
            if phase != "first" {
                precondition(saved(), "Saved preference must survive the relaunch")
                UserDefaults.standard.set(true, forKey: MacWorkspace.connectNotificationsFlag)
                try writeMarker("42")
                simulated[.notifications] = phase == "restart" ? .connected : .pending
                try await navigate(connections: true)
                if phase == "restart" {
                    try await expect("restart", ["Notifications=" + on], absent: [connectButton, "Turn Off"])
                } else {
                    // macOS permission revoked: Hearth still offers Connect and a way to clear its saved preference.
                    try await expect("revoked", ["Notifications=" + off, connectButton, "AXButton:Turn Off Notifications"],
                                     absent: ["Notifications=" + on, "(no press)"])
                    precondition(Self.press("Turn Off Notifications", in: view), "Turn Off press failed")
                    try await settle()
                    try await expect("cleared", ["Notifications=" + off, connectButton], absent: ["Turn Off"])
                    precondition(!saved())
                }
                precondition(requests.isEmpty)
                print("HEA-604 \(phase) checks passed")
                return
            }
            // Default off: the old toggle stays, no Connect button, nothing is requested.
            try writeMarker("42")
            try await navigate(connections: true)
            try await expect("flag off", ["=Files"], absent: [connectButton, "Notifications="])
            precondition(requests.isEmpty)

            // On: a verified pane offers a native, labelled button. Opening it requests nothing.
            UserDefaults.standard.set(true, forKey: MacWorkspace.connectNotificationsFlag)
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("flag on", ["Notifications=" + off, connectButton], absent: ["(no press)"])
            precondition(requests.isEmpty && !saved())

            // Denial: stays disconnected, explains, links to System Settings, saves nothing.
            granting = .denied
            try await click()
            try await expect("denied", ["Notifications=" + off, denial, "AXLink:" + settingsLink], absent: [cancelled, "(no press)"])
            precondition(requests == [.notifications] && !saved() && opened.isEmpty)
            // Activating the rendered link opens exactly the Notifications pane.
            precondition(Self.press(settingsLink, role: .link, in: view), "Settings link press failed")
            try await settle()
            precondition(opened == [FirstLaunchConnection.notifications.settingsURL], "Link opened \(opened)")
            // Reopening Connections: the passive check still knows macOS denied access, so the link stays. Nothing is requested.
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("denied after reopen", ["Notifications=" + off, "AXLink:" + settingsLink], absent: ["(no press)"])
            precondition(requests == [.notifications] && !saved())

            // Cancellation: stays disconnected with retry guidance and no Settings link.
            simulated[.notifications] = .pending
            granting = .failed
            try await keyboard()
            try await expect("cancelled", ["Notifications=" + off, cancelled], absent: [denial, settingsLink])
            precondition(requests.count == 2 && !saved())

            // Saved access lost between polls: the still-visible button must not ask macOS.
            try writeMarker("41")
            _ = Self.press("Connect Notifications", in: view)
            try await settle()
            precondition(requests.count == 2 && !saved(), "Stale Connect asked macOS after access was lost")
            try writeMarker("42")
            try await expect("restored", ["Notifications=" + off, connectButton], absent: ["Access controls unavailable"])

            // Saved access lost while macOS asks: permission is granted but nothing is saved.
            granting = .connected
            pauseRequest = true
            try await press()
            precondition(resumeRequest != nil)
            try writeMarker("41")
            pauseRequest = false
            resumeRequest?.resume()
            try await expect("lost access", ["Access controls unavailable", "Reopen Connections"],
                             absent: ["Notifications=" + on, "Notifications=" + off])
            // Exact button labels: "AXButton:Connect" is a prefix of the sidebar "AXButton:Connections".
            let lost = await texts()
            precondition(!lost.contains(connectButton) && !lost.contains("AXButton:Connect") &&
                         !lost.contains(connectButton + " (no press)") && !lost.contains("AXButton:Connect (no press)"),
                         "lost access still offers Connect: \(lost)")
            precondition(!saved())

            // Access verified again, permission still pending: Connect grants it, saves, and the first render shows Connected.
            try writeMarker("42")
            simulated[.notifications] = .pending
            try await expect("recovered", ["Notifications=" + off, connectButton])
            let before = requests.count
            try await press()
            let after = await texts()
            precondition(requests.count == before + 1, "Connect did not request the first-time grant")
            precondition(after.contains("Notifications=" + on) && !after.contains(connectButton) && saved(),
                         "First render after grant was not Connected: \(after)")

            // Fresh launches (restart, revoked) are run by the test against this same support folder.
            print("HEA-604 flag, denial, cancellation, lost access and success checks passed")
            return
        }
        if let fallback = fixture.fallback {
            simulated = [.calendar: .denied, .email: .connected, .files: .failed]
            try await navigate(connections: true)
            await check(fallback)
            precondition(reads == FirstLaunchConnection.allCases)
            let text = await Task.detached { inspect() }.value.joined(separator: " ")
            precondition(text.contains("Access controls unavailable") && text.contains("Reopen Connections"))
            precondition(!text.contains("macOS grants full Calendar access") && !text.contains("=Connected"))

            // Exercise the real marker check in a disposable HOME. Never take either
            // catalog branch while management is active.
            simulated = [.calendar: .denied, .email: .denied]
            try await navigate(connections: false)
            let data = HearthPaths.shared.dataDirectory.resolvingSymlinksInPath()
            precondition(data.path.hasPrefix(root.resolvingSymlinksInPath().path + "/"))
            try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
            let marker = data.appendingPathComponent("connection-scopes-runtime.json")
            let defaults = UserDefaults(suiteName: "hea567-\(UUID())")!
            defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true,
                                         HearthEngineStore.userDefaultsKey: "nb"])
            DaemonManager.preferences = defaults
            let fake = FakeLaunchctlRunner()
            fake.responses["gui/\(getuid())/com.hearth.nb"] = "pid = 42"
            DaemonManager.launchctlRunner = fake
            func writeMarker(_ pid: String) throws {
                try JSONEncoder().encode([pid, data.appendingPathComponent("fictional.sqlite").path])
                    .write(to: marker, options: .atomic)
            }
            func expectControls(_ visible: Bool) async throws {
                for _ in 0..<12 {
                    try await settle()
                    let pane = await Task.detached { inspect() }.value.joined(separator: " ")
                    if pane.contains("macOS grants full Calendar access") == visible &&
                        pane.contains("Access controls unavailable") != visible { return }
                }
                let texts = await Task.detached { inspect() }.value
                preconditionFailure("Expected managed controls \(visible), saw \(texts)")
            }
            try writeMarker("41")
            try await navigate(connections: true)
            try await expectControls(false)
            await check(["Access denied", "Access denied", "Unconfirmed", "Unconfirmed"])
            try writeMarker("42")
            let verified = await DaemonManager.shared.connectionScopeDatabase()
            precondition(verified == data.appendingPathComponent("fictional.sqlite").path, "Expected verified fake marker")
            try await expectControls(true)
            try writeMarker("41")
            try await expectControls(false)
            await check(["Access denied", "Access denied", "Unconfirmed", "Unconfirmed"])
            print("HEA-567 unavailable, stale, verified and lost marker checks passed")
            return
        }
        let pending = Array(repeating: "Unconfirmed", count: 4)
        for _ in 0..<2 {
            try await navigate(connections: true)
            await check(pending)
            precondition(reads == FirstLaunchConnection.allCases)
            try await navigate(connections: false)
            await check([])
            precondition(reads.isEmpty)
        }
        simulated = [.calendar: .connected, .email: .denied, .notifications: .failed]
        pauseEmail = true
        try await navigate(connections: true)
        precondition(resumeEmail != nil)
        await check(["Mac permission granted", "Checking…", "Checking…", "Checking…"])
        pauseEmail = false
        resumeEmail?.resume()
        try await settle()
        guard let mixed = fixture.mixed else { preconditionFailure("Missing expected AX rows") }
        await check(mixed)
        precondition(reads == FirstLaunchConnection.allCases)

        try await navigate(connections: false)
        simulated[.email] = .connected
        try await navigate(connections: true)
        await check(["Mac permission granted", "Mail automation allowed", "Unconfirmed", "Check failed"])
        precondition(reads == FirstLaunchConnection.allCases)

        try await navigate(connections: false)
        simulated[.files] = .connected
        simulated[.notifications] = .connected
        try await navigate(connections: true)
        await check(["Mac permission granted", "Mail automation allowed", "Setup folder readable", "Mac permission granted"])
        precondition(reads == FirstLaunchConnection.allCases)
    }
}
