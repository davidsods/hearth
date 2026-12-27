import AppKit
import SwiftUI

@main @MainActor
struct DraftGuardChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Draft guard check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    // Query only our own offscreen panel, leaving the main thread free to handle AX.
    nonisolated static func locate(_ label: String) -> (CGPoint, Bool) {
        func find(_ element: AXUIElement) -> AXUIElement? {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            if attribute("AXRole") as? String == "AXButton",
               attribute("AXDescription") as? String == label { return element }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                if let match = find(child) { return match }
            }
            return nil
        }
        guard let button = find(AXUIElementCreateApplication(getpid())) else { fatalError("Missing \(label)") }
        var enabled: CFTypeRef?
        AXUIElementCopyAttributeValue(button, "AXEnabled" as CFString, &enabled)
        guard let active = enabled as? Bool else { fatalError("Missing button state") }
        var position: CFTypeRef?
        var size: CFTypeRef?
        AXUIElementCopyAttributeValue(button, "AXPosition" as CFString, &position)
        AXUIElementCopyAttributeValue(button, "AXSize" as CFString, &size)
        var origin = CGPoint.zero, bounds = CGSize.zero
        precondition(AXValueGetValue(position as! AXValue, .cgPoint, &origin))
        precondition(AXValueGetValue(size as! AXValue, .cgSize, &bounds))
        return (CGPoint(x: origin.x + bounds.width / 2, y: origin.y + bounds.height / 2), active)
    }

    static func verify() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let support = root.appendingPathComponent(UUID().uuidString)
        try FirstLocalChatHistory.write([.init(role: "user", content: fixture.prompt),
                                         .init(role: "assistant", content: fixture.reply)], to: support)
        let data = support.appendingPathComponent("data")
        try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
        let card: [String: Any] = ["chat": "first", "state": "proposed", "summary": "Synthetic check",
                                   "note": "", "next": "", "can_resume": false]
        try JSONSerialization.data(withJSONObject: ["checks": [card], "updates": []])
            .write(to: data.appendingPathComponent("mac-checks.json"))
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                   guardRoot: nil, python: root,
                                   runtime: .init(enabled: { true }, running: { false },
                                                  run: { _ in fatalError("Unexpected check action") },
                                                  notify: { _, _ in fatalError("Unexpected notification") }))
        let empty = store.create()!
        await store.refreshChecks()
        let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Unexpected permission") })
        let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 800, height: 560),
                            styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.ignoresMouseEvents = true
        panel.alphaValue = 0
        panel.contentView = view
        panel.orderBack(nil)
        defer { panel.orderOut(nil) }
        func settle() async throws {
            try await Task.sleep(for: .milliseconds(300))
            view.layoutSubtreeIfNeeded()
        }
        func select(_ id: URL) async throws {
            store.open(chat: id == support ? "first" : id.lastPathComponent, update: "latest")
            try await settle()
            precondition(store.target == nil)
        }
        try await settle()
        func tryButton(_ label: String) async -> Bool {
            let (center, enabled) = await Task.detached { locate(label) }.value
            let point = panel.convertPoint(fromScreen: CGPoint(x: center.x, y: NSScreen.screens[0].frame.maxY - center.y))
            func find(in node: NSView) -> NSButton? {
                if let button = node as? NSButton, button.convert(button.bounds, to: nil).contains(point) { return button }
                for child in node.subviews {
                    if let match = find(in: child) { return match }
                }
                return nil
            }
            guard let button = find(in: view) else { fatalError("Missing native button for \(label)") }
            precondition(button.isEnabled == enabled)
            button.performClick(nil)
            return enabled
        }
        let cases = [(empty, FirstLaunch.suggestion, fixture.prompt, FirstLaunch.suggestion),
                     (support, "Edit", "Summarize the rehearsal plan\nKeep this line", "Change the check to ")]
        var losses: [String] = []
        for (id, label, draft, replacement) in cases {
            try await select(id)
            store.setDraft(draft, in: id)
            try await settle()
            let enabled = await tryButton(label)
            try await settle()
            try await select(id == empty ? support : empty)
            try await select(id)
            let current = store.chats.first { $0.id == id }!
            if current.draft != draft { losses.append(label) }
            else { precondition(!enabled && current.canSend) }
            store.setDraft("", in: id)
            try await settle()
            let retried = await tryButton(label)
            try await settle()
            precondition(retried && store.chats.first { $0.id == id }?.draft == replacement)
        }
        precondition(losses.isEmpty, "Overwritten drafts: \(losses)")
        precondition(store.check(in: support)?.state == .proposed)
        precondition(store.chats.map { $0.messages.count } == [2, 0])
    }
}
