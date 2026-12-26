import AppKit
import SwiftUI

@main @MainActor
struct EmptyChatChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Empty chat check failed: \(error)") }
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
            if role == "AXButton" { texts.append("button:" + label) }
            if role == "AXStaticText" { texts.append("text:" + (attribute("AXValue") as? String ?? label)) }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                visit(child)
            }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return texts
    }

    static func verify() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let hint = "text:Try asking “\(fixture.prompt)”"
        let suggestion = "button:" + FirstLaunch.suggestion
        for enabled in [false, true] {
            let support = root.appendingPathComponent(UUID().uuidString)
            try FirstLocalChatHistory.write([.init(role: "user", content: fixture.prompt),
                                             .init(role: "assistant", content: fixture.reply)], to: support)
            let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                       guardRoot: nil, python: root,
                                       runtime: .init(enabled: { enabled }, running: { false },
                                                      run: { _ in fatalError("Unexpected check") },
                                                      notify: { _, _ in fatalError("Unexpected notification") }))
            let id = store.create()!
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Unexpected permission") })
            let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 660, height: 420),
                                 styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            window.ignoresMouseEvents = true
            window.alphaValue = 0
            window.contentView = view
            window.orderBack(nil)
            defer { window.orderOut(nil) }
            func snapshot() async throws -> [String] {
                try await Task.sleep(for: .milliseconds(400))
                view.layoutSubtreeIfNeeded()
                let elements = await Task.detached { inspect() }.value
                precondition(elements.contains("button:New Chat"), "Missing workspace AX hierarchy")
                return elements
            }
            let initial = try await snapshot()
            precondition(initial.contains(hint) == !enabled, "Missing or misplaced general hint")
            precondition(initial.contains(suggestion) == enabled)
            precondition(store.chats.last?.draft == "" && store.chats.last?.canSend == false)
            let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
            view.cacheDisplay(in: view.bounds, to: bitmap)
            try bitmap.representation(using: .png, properties: [:])!.write(to: root.appendingPathComponent("chat-\(enabled).png"))

            let draft = "Synthetic first line\nSecond line"
            store.setDraft(draft, in: id)
            let editing = try await snapshot()
            precondition(!editing.contains(hint))
            store.open(chat: "first", update: "latest")
            let existing = try await snapshot()
            precondition(store.target == nil && !existing.contains(hint) && !existing.contains(suggestion))
            store.open(chat: id.lastPathComponent, update: "latest")
            let back = try await snapshot()
            precondition(store.target == nil && !back.contains(hint))
            precondition(store.chats.last?.draft == draft && store.chats.last?.messages.isEmpty == true)
            store.setDraft("", in: id)
            let cleared = try await snapshot()
            precondition(cleared.contains(hint) == !enabled && cleared.contains(suggestion) == enabled)
        }
    }
}
