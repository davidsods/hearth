import AppKit
import SwiftUI

final class CopyReplyApplication: NSApplication {
    weak var workspace: NSWindow?
    override var keyWindow: NSWindow? { workspace?.attachedSheet ?? workspace }
    override var mainWindow: NSWindow? { workspace }
}

@main @MainActor
struct CopyReplyChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = CopyReplyApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do {
                try await verify()
            } catch { fatalError("Reply check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    static func descendants<T: NSView>(_ type: T.Type, in view: NSView) -> [T] {
        view.subviews.compactMap { $0 as? T } + view.subviews.flatMap { descendants(type, in: $0) }
    }

    // Ask AX for this process only. Leave the main thread free to service the request.
    nonisolated static func frames(containing marker: String, buttonsOnly: Bool = false) -> [CGRect] {
        var matches: [CGRect] = []
        func visit(_ element: AXUIElement) {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            let label = attribute("AXDescription") as? String ?? ""
            let value = attribute("AXValue") as? String ?? ""
            if (!buttonsOnly || attribute("AXRole") as? String == "AXButton"),
               (label.contains(marker) || value.contains(marker)),
               let position = attribute("AXPosition"), let size = attribute("AXSize") {
                if buttonsOnly {
                    var actions: CFArray?
                    AXUIElementCopyActionNames(element, &actions)
                    precondition((actions as? [String])?.contains("AXPress") == true)
                }
                var origin = CGPoint.zero, bounds = CGSize.zero
                if AXValueGetValue(position as! AXValue, .cgPoint, &origin),
                   AXValueGetValue(size as! AXValue, .cgSize, &bounds) {
                    matches.append(CGRect(origin: origin, size: bounds))
                }
            }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                visit(child)
            }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return matches
    }

    static func verify() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            let plain = String(repeating: fixture.reply + " 🍂\n", count: 48) + "Last line"
            let code = String(repeating: "let mark = **literal**\n", count: 45)
            let rich = "**Start**\n- first\n1. [Info](https://example.invalid)\n```swift\n" + code + "```\nEnd"
            let rendered = "Start\n•\tfirst\n1.\tInfo (https://example.invalid)\n" + code + "End"
            let answers = [plain, rich]
            var rows = [FirstLocalChatMessage]()
            for answer in answers {
                rows.append(.init(role: "user", content: fixture.prompt))
                rows.append(.init(role: "assistant", content: answer))
            }
            try FirstLocalChatHistory.write(rows, to: support)
            let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                       guardRoot: nil, python: root, runtime: .init(enabled: { false }))
            store.load()
            let original = store.create()!
            store.setDraft("Only unsent", in: original)
            store.setDraft("Still editing", in: store.chats[0].id)
            var writes = [String]()
            var succeeds = true
            func write(_ text: String) -> Bool { writes.append(text); return succeeds }
            var workspace = MacWorkspace(store: store) { _, _ in fatalError("Permission") }
            workspace.writeReply = write
            let view = NSHostingView(rootView: workspace)
            let panel = NSPanel(contentRect: NSRect(origin: CGPoint(x: -30000, y: -30000), size: size),
                                styleMask: [.titled, .nonactivatingPanel, .resizable], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            panel.alphaValue = 0
            panel.contentView = view
            (NSApp as! CopyReplyApplication).workspace = panel
            panel.orderBack(nil)
            defer { panel.orderOut(nil); panel.contentView = nil }
            func settle() async throws {
                try await Task.sleep(for: .milliseconds(400))
                view.layoutSubtreeIfNeeded()
            }
            func press(_ label: String) async throws {
                let buttons = await Task.detached { frames(containing: label, buttonsOnly: true) }.value
                precondition(buttons.count == 1, "Expected one \(label), found \(buttons.count)")
                let frame = buttons[0]
                let point = panel.convertPoint(fromScreen: CGPoint(x: frame.midX, y: NSScreen.screens[0].frame.maxY - frame.midY))
                precondition(view.bounds.contains(view.convert(point, from: nil)), "Offscreen button")
                func mouse(_ type: NSEvent.EventType) -> NSEvent {
                    NSEvent.mouseEvent(with: type, location: point, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                       windowNumber: panel.windowNumber, context: nil, eventNumber: 1, clickCount: 1, pressure: 1)!
                }
                NSApp.postEvent(mouse(.leftMouseUp), atStart: false)
                panel.sendEvent(mouse(.leftMouseDown))
                try await settle()
            }
            try await settle()
            try await press(String(fixture.prompt.prefix(12)))
            let chat = store.chats[0]
            let scroll = descendants(NSScrollView.self, in: view).first { $0.bounds.width > 300 }!
            let document = scroll.documentView!
            document.scroll(.zero)
            try await settle()
            let field = descendants(NSTextField.self, in: view).first { $0.stringValue == plain }!
            func reveal(_ control: NSView) async throws {
                // LazyVStack replaces estimated heights as neighboring rows appear.
                for _ in 0..<4 {
                    let y = control.convert(control.bounds, to: document).minY
                    document.scroll(NSPoint(x: 0, y: y - 48))
                    try await settle()
                    let top = control.convert(control.bounds, to: scroll.contentView).minY - scroll.contentView.bounds.minY
                    if (32...64).contains(top) { break }
                }
                precondition(control.bounds.height > scroll.contentView.bounds.height)
            }
            try await reveal(field)
            precondition(field.isSelectable && writes.isEmpty)
            try await press("Copy reply, message 2")
            precondition(writes == [plain])
            document.scroll(NSPoint(x: 0, y: field.convert(field.bounds, to: document).maxY - 48))
            try await settle()
            let text = descendants(NSTextView.self, in: view).first { $0.string == rendered }!
            precondition(text.isSelectable)
            try await reveal(text)
            panel.makeFirstResponder(text)
            let range = NSRange(location: 2, length: 6)
            text.setSelectedRange(range)
            try await settle()
            try await reveal(text)
            let before = scroll.contentView.bounds.origin
            precondition(text.selectedRange() == range && writes == [plain])
            try await press("Copy reply, message 4")
            precondition(writes == [plain, rendered], "write count \(writes.count) y \(before.y) vs \(text.convert(text.bounds, to: document).minY)")
            precondition(text.selectedRange() == range, "selection \(text.selectedRange())")
            precondition(scroll.contentView.bounds.origin == before)
            succeeds = false
            try await press("Copy reply, message 4")
            precondition(writes == [plain, rendered, rendered], "failure count \(writes.count)")
            succeeds = true
            try await press("Copy failed, retry message 4")
            precondition(writes == [plain, rendered, rendered, rendered])
            let retry = await Task.detached { frames(containing: "Copy failed", buttonsOnly: true) }.value
            precondition(retry.isEmpty)
            try await press("Untitled Chat")
            precondition(writes.count == 4 && store.chats[0].draft == "Still editing")
            precondition(store.chats.last?.draft == "Only unsent")
            let other = await Task.detached { frames(containing: "Copy reply", buttonsOnly: true).count }.value
            precondition(other == 0)
            func rejected(_ row: FirstLocalChatMessage, _ index: Int, _ selected: URL) {
                precondition(!MacWorkspace.copyReply(row, at: index, in: chat.id, selected: selected,
                                                    chats: store.chats, write: write))
            }
            rejected(rows[1], 1, original)
            rejected(rows[1], 3, chat.id)
            rejected(rows[1], 7, chat.id)
            rejected(rows[0], 0, chat.id)
            rejected(.init(role: "assistant", content: plain, update: "stale"), 1, chat.id)
            precondition(writes.count == 4)
            print("Copy reply", size.width, "exact writes, selection, scroll, stale, other draft and failure passed")
        }
    }
}
