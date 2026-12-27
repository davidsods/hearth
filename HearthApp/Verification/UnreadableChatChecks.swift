import AppKit
import SwiftUI

@main @MainActor
struct UnreadableChatChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Unreadable chat check failed: \(error)") }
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
            if role == "AXButton" {
                texts.append("button:" + label)
                if attribute("AXEnabled") as? Bool == true { texts.append("enabled:" + label) }
            }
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
        var exposed = 0
        var recovered = 0
        for enabled in [true, false] {
            let support = root.appendingPathComponent(UUID().uuidString)
            try FirstLocalChatHistory.write([.init(role: "user", content: fixture.prompt),
                                             .init(role: "assistant", content: fixture.reply)], to: support)
            let malformed = [Data("{".utf8), Data([0xff, 0x7b])]
            var originals: [URL: Data] = [:]
            for bytes in malformed {
                let dir = support.appendingPathComponent("workspace-chats/\(UUID())", isDirectory: true)
                try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
                let file = FirstLocalChatHistory.file(in: dir)
                try bytes.write(to: file)
                originals[file] = bytes
            }
            let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                       guardRoot: nil, python: root,
                                       runtime: .init(enabled: { enabled }, running: { false },
                                                      run: { _ in fatalError("Unexpected check") },
                                                      notify: { _, _ in fatalError("Unexpected notification") }))
            let empty = store.create()!
            let broken = store.chats.filter { !$0.readable }
            precondition(broken.count == 2 && store.chats.count == 4)
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Unexpected permission") })
            let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 660, height: 420),
                                styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            panel.alphaValue = 0
            panel.contentView = view
            panel.orderBack(nil)
            defer { panel.orderOut(nil) }
            func snapshot() async throws -> [String] {
                try await Task.sleep(for: .milliseconds(400))
                view.layoutSubtreeIfNeeded()
                return await Task.detached { inspect() }.value
            }
            func assertEmpty(_ labels: [String]) {
                precondition(labels.contains("button:Send") && !labels.contains("enabled:Send"))
                precondition(labels.contains(hint) == !enabled && labels.contains(suggestion) == enabled)
                precondition(labels.contains("enabled:" + FirstLaunch.suggestion) == enabled)
            }
            let initial = try await snapshot()
            assertEmpty(initial)
            for chat in broken {
                store.open(chat: chat.id.lastPathComponent, update: "latest")
                let labels = try await snapshot()
                precondition(store.target == nil && labels.contains("text:Hearth couldn’t read this chat."))
                precondition(!labels.contains("button:Send") && !labels.contains(hint))
                if labels.contains("enabled:" + FirstLaunch.suggestion) { exposed += 1 }
                if labels.contains("button:Unavailable Chat, 1 of 2"),
                   labels.contains("button:Unavailable Chat, 2 of 2"),
                   labels.contains("button:Untitled Chat"),
                   labels.contains("text:Choose New Chat to start a separate conversation."),
                   labels.contains("enabled:New Chat"), !labels.contains(suggestion) { recovered += 1 }
            }
            if enabled {
                // A pre-existing check can also offer draft text where no composer exists.
                let data = support.appendingPathComponent("data")
                try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
                let card: [String: Any] = ["chat": broken.last!.id.lastPathComponent, "state": "proposed",
                                           "summary": "Synthetic check", "note": "", "next": "", "can_resume": false]
                try JSONSerialization.data(withJSONObject: ["checks": [card], "updates": []])
                    .write(to: data.appendingPathComponent("mac-checks.json"))
                await store.refreshChecks()
                let cardLabels = try await snapshot()
                precondition(cardLabels.contains("button:Edit") && !cardLabels.contains("enabled:Edit"))
            }
            let key = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command,
                timestamp: 0, windowNumber: panel.windowNumber, context: nil, characters: "n",
                charactersIgnoringModifiers: "n", isARepeat: false, keyCode: 45)!
            precondition(panel.performKeyEquivalent(with: key))
            let fresh = try await snapshot()
            assertEmpty(fresh)
            let new = store.chats.last!
            precondition(store.chats.count == 5 && new.id != empty && new.readable && new.messages.isEmpty)
            precondition(store.chats.allSatisfy { $0.draft.isEmpty && !$0.sending })
            for (file, bytes) in originals {
                let actual = try Data(contentsOf: file)
                precondition(actual == bytes)
            }
        }
        precondition(exposed == 0, "Enabled starters on unreadable chats: \(exposed)")
        precondition(recovered == 4, "Missing recovery or distinct sidebar labels")
    }
}
