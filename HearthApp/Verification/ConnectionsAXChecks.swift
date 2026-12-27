import AppKit
import SwiftUI

@main @MainActor
struct ConnectionsAXChecks {
    struct Fixture: Decodable {
        let title, reply: String
        let mixed, fallback: [String]?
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
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                visit(child)
            }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return texts
    }

    static func verify() async throws {
        DaemonManager.launchctlRunner = NoService()
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let support = root.appendingPathComponent(UUID().uuidString)
        try FirstLocalChatHistory.write([.init(role: "user", content: fixture.title),
                                         .init(role: "assistant", content: fixture.reply)], to: support)
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                   guardRoot: nil, python: root, runtime: .init(enabled: { false }))
        var reads: [FirstLaunchConnection] = []
        var simulated: [FirstLaunchConnection: FirstLaunchOutcome] = [:]
        var pauseEmail = false
        var resumeEmail: CheckedContinuation<Void, Never>?
        let view = NSHostingView(rootView: MacWorkspace(store: store) { service, request in
            precondition(!request, "Inspecting Connections must never request access")
            reads.append(service)
            if service == .email && pauseEmail {
                await withCheckedContinuation { resumeEmail = $0 }
            }
            return simulated[service] ?? .pending
        })
        let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 760, height: 480),
                             styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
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
            let rail = buttons(view).filter { $0.convert($0.bounds, to: nil).maxX < 206 }
            precondition(rail.count == 3)
            reads.removeAll()
            rail[connections ? 2 : 1].performClick(nil)
            try await settle()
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
