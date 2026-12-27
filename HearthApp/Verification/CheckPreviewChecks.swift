import SwiftUI

@main @MainActor
struct CheckPreviewChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
        let expected: [String: String]
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Preview check failed: \(error)") }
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
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let support = root.appendingPathComponent(UUID().uuidString)
        try FirstLocalChatHistory.write([.init(role: "user", content: fixture.prompt),
                                         .init(role: "assistant", content: fixture.reply)], to: support)
        let data = support.appendingPathComponent("data")
        try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
        let card: [String: Any] = ["chat": "first", "state": "proposed", "summary": "Synthetic check",
                                   "note": "", "next": "", "can_resume": false]
        let file = data.appendingPathComponent("mac-checks.json")
        let snapshot = try JSONSerialization.data(withJSONObject: ["checks": [card], "updates": []])
        try snapshot.write(to: file)
        var prompts = 0, deliveries = 0, actions = 0
        func verifyCase(_ key: String, _ outcome: FirstLaunchOutcome, saved: Bool = true,
                        running: Bool = true, phase: ScenePhase = .active) async throws {
            try ConnectionScopes(notifications: saved).save(in: support)
            let preferences = try Data(contentsOf: ConnectionScopes.file(in: support))
            var reads = 0
            let runtime = MacChecks.Runtime(enabled: { true }, running: { running }, run: { _ in
                actions += 1
                fatalError("Unexpected action")
            }, notify: { _, _ in
                deliveries += 1
                fatalError("Unexpected delivery")
            })
            let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                       guardRoot: nil, python: root, runtime: runtime)
            await store.refreshChecks()
            let workspace = MacWorkspace(store: store) { source, request in
                if request { prompts += 1 }
                precondition(source == .notifications && !request)
                reads += 1
                return outcome
            }
            let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 660, height: 420),
                                styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            panel.alphaValue = 0
            panel.contentView = NSHostingView(rootView: workspace.environment(\.scenePhase, phase))
            panel.orderBack(nil)
            defer { panel.orderOut(nil); panel.contentView = nil }
            try await Task.sleep(for: .milliseconds(500))
            let texts = await Task.detached { inspect() }.value
            guard let expected = fixture.expected[key] else { fatalError("Missing preview for \(key)") }
            precondition(texts.contains { $0.hasSuffix("=" + expected) }, "Unexpected preview: \(texts)")
            precondition(!texts.contains { $0.contains("with a Mac notification") })
            precondition(reads == (running && saved ? 1 : 0))
            let after = try Data(contentsOf: ConnectionScopes.file(in: support))
            let checks = try Data(contentsOf: file)
            precondition(after == preferences && checks == snapshot)
            print(key, phase, expected)
        }
        try await verifyCase("off", .connected, saved: false)
        try await verifyCase("stopped", .connected, running: false)
        try await verifyCase("denied", .denied)
        try await verifyCase("unknown", .pending)
        try await verifyCase("unknown", .failed)
        try await verifyCase("ready", .connected)
        try await verifyCase("ready", .connected, phase: .background)
        precondition(prompts == 0 && deliveries == 0 && actions == 0)
    }
}
