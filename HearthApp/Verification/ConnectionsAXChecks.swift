import AppKit
import SwiftUI

@main @MainActor
struct ConnectionsAXChecks {
    struct Fixture: Decodable {
        let title, reply: String
        let mixed: [String]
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
        let disconnected = Array(repeating: "Disconnected", count: 4)
        for _ in 0..<2 {
            try await navigate(connections: true)
            await check(disconnected)
            precondition(reads == FirstLaunchConnection.allCases)
            try await navigate(connections: false)
            await check([])
            precondition(reads.isEmpty)
        }
        simulated = [.calendar: .connected, .email: .denied, .notifications: .failed]
        pauseEmail = true
        try await navigate(connections: true)
        precondition(resumeEmail != nil)
        await check(["Connected", "Checking…", "Checking…", "Checking…"])
        pauseEmail = false
        resumeEmail?.resume()
        try await settle()
        await check(fixture.mixed)
        precondition(reads == FirstLaunchConnection.allCases)

        try await navigate(connections: false)
        simulated[.email] = .connected
        try await navigate(connections: true)
        await check(["Connected", "Connected", "Disconnected", "Couldn’t connect"])
        precondition(reads == FirstLaunchConnection.allCases)
    }
}
