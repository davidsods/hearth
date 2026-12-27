import AppKit
import SwiftUI

final class LastLineApplication: NSApplication {
    weak var workspace: NSWindow?
    override var keyWindow: NSWindow? { workspace?.attachedSheet ?? workspace }
    override var mainWindow: NSWindow? { workspace }
}

@main @MainActor
struct LastLineChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = LastLineApplication.shared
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
        var failures = 0
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            let line = "🌿  Visit the pier before lunch\n"
            let prefix = String(repeating: line, count: 42)
            let wrapped = "Follow the winding trail beside the river until the old bridge and turn left toward the lighthouse by the waves"
            let answers = [
                prefix + fixture.reply,
                prefix + "🍂 **Follow**" + wrapped.dropFirst("Follow".count),
                String(repeating: line, count: 21) + "Middle marker\n" + String(repeating: line, count: 20),
                "Short answer",
                prefix + "Keep walking",
                prefix + "View from the cliffs",
                prefix + "Last destination"
            ]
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
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            let panel = NSPanel(contentRect: NSRect(origin: CGPoint(x: -30000, y: -30000), size: size),
                                styleMask: [.titled, .nonactivatingPanel, .resizable], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            panel.alphaValue = 0
            panel.contentView = view
            (NSApp as! LastLineApplication).workspace = panel
            panel.orderBack(nil)
            defer { panel.orderOut(nil); panel.contentView = nil }
            func settle() async throws {
                try await Task.sleep(for: .milliseconds(400))
                view.layoutSubtreeIfNeeded()
            }
            func key(_ window: NSWindow, _ text: String, _ code: UInt16 = 0,
                     _ flags: NSEvent.ModifierFlags = []) -> NSEvent {
                NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0,
                                 windowNumber: window.windowNumber, context: nil, characters: text,
                                 charactersIgnoringModifiers: text, isARepeat: false, keyCode: code)!
            }
            func type(_ window: NSWindow, _ text: String) async throws {
                for char in text { window.sendEvent(key(window, String(char))) }
                try await settle()
                precondition((window.firstResponder as? NSTextView)?.string == text, "typing \(text)")
            }
            func find(_ phrase: String) async throws -> NSWindow {
                precondition(panel.performKeyEquivalent(with: key(panel, "f", 3, .command)), "Find shortcut")
                try await settle()
                guard let sheet = panel.attachedSheet else { fatalError("Missing sheet") }
                precondition((sheet.firstResponder as? NSTextView)?.string == "")
                try await type(sheet, phrase)
                return sheet
            }
            try await settle()
            let targets = [(0, fixture.reply), (1, wrapped), (2, "Middle marker"), (3, "Short answer"),
                           (6, "Last destination")]
            for (i, query) in targets {
                let hits = MacWorkspace.SearchHit.matches(query, in: MacWorkspace.SavedTranscript.readable(in: store.chats))
                precondition(hits.count == 1 && hits[0].id.chat == store.chats[0].id && hits[0].id.offset == 2 * i + 1)
                let sheet = try await find(query)
                let buttons = await Task.detached { frames(containing: query, buttonsOnly: true) }.value
                precondition(buttons.count == 1)
                sheet.sendEvent(key(sheet, "\r", 36))
                try await settle()
                precondition(panel.attachedSheet == nil && view.bounds.size == size)
                let displayed = answers[i].replacingOccurrences(of: "**", with: "")
                let range = (displayed as NSString).range(of: query)
                precondition(hits[0].range == range && hits[0].isCurrent(in: store.chats))
                let scroll = descendants(NSScrollView.self, in: view).first { $0.bounds.width > 300 }!
                let document = scroll.documentView!
                let text = descendants(NSTextView.self, in: view).first { $0.string == displayed }!
                var highlighted = NSRange()
                let color = text.textStorage!.attribute(.backgroundColor, at: range.location, longestEffectiveRange: &highlighted,
                                                        in: NSRange(location: 0, length: displayed.utf16.count))
                precondition(color != nil && highlighted == range)
                let labels = await Task.detached { frames(containing: "Match:") }.value
                precondition(!labels.isEmpty)
                let layout = text.layoutManager!
                let glyphs = layout.glyphRange(forCharacterRange: range, actualCharacterRange: nil)
                let ink = layout.boundingRect(forGlyphRange: glyphs, in: text.textContainer!)
                let rect = text.convert(ink.offsetBy(dx: text.textContainerOrigin.x, dy: text.textContainerOrigin.y), to: document)
                let composer = descendants(NSTextField.self, in: view).first { $0.isEditable }!
                let field = composer.convert(composer.bounds, to: document)
                let port = scroll.documentVisibleRect
                print("probe", size.width, i, rect.minY, rect.maxY, port.minY, port.maxY, "composer", field.minY)
                fflush(stdout)
                if i == 1 { precondition(rect.height > 20, "Expected wrapping") }
                if !port.contains(rect) || rect.maxY > field.minY { failures += 1 }
                document.scrollToVisible(CGRect(x: 0, y: 0, width: 1, height: 1))
                try await settle()
                precondition(!scroll.documentVisibleRect.intersects(rect), "Unexpected snap back")
                precondition(store.chats.first?.draft == "Still editing" && store.chats.last?.draft == "Only unsent")
                precondition(store.chats[0].messages[2 * i + 1].content == answers[i])
            }
        }
        precondition(failures == 0, "Clipped matches: \(failures)")
    }
}
