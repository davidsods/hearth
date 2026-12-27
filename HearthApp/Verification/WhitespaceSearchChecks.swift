import AppKit
import SwiftUI

final class WhitespaceApplication: NSApplication {
    weak var workspace: NSWindow?
    override var keyWindow: NSWindow? { workspace?.attachedSheet ?? workspace }
    override var mainWindow: NSWindow? { workspace }
}

@main @MainActor
struct WhitespaceSearchChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = WhitespaceApplication.shared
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
        typealias Hit = MacWorkspace.SearchHit
        typealias Saved = MacWorkspace.SavedTranscript
        let gaps = [" ", "  ", "\n", "\r\n", "\t", "\u{a0}"]
        let phrase = "turquoise notebook"
        var pairs = 0
        for gap in gaps {
            let span = "TURQUOISE" + gap + "notebook"
            let source = "🗺️  café\t  " + span
            var chat = WorkspaceChats.Chat(id: root)
            chat.messages = [.init(role: "user", content: fixture.prompt),
                             .init(role: "assistant", content: source, update: "event")]
            let saved = Saved.readable(in: [chat])
            for separator in gaps {
                let hits = Hit.matches("  turquoise" + separator + "notebook ", in: saved)
                guard let hit = hits.first else { continue }
                precondition(hits.count == 1 && hit.id.chat == root && hit.id.offset == 1)
                precondition(hit.role == "assistant" && hit.update == "event" && hit.content == source)
                precondition(hit.range == (source as NSString).range(of: span) && hit.isCurrent(in: [chat]))
                precondition(hit.excerpt == "🗺️ café TURQUOISE notebook")
                for changed in [FirstLocalChatMessage(role: "user", content: source, update: "event"),
                                .init(role: "assistant", content: source, update: "other"),
                                .init(role: "assistant", content: source + "!", update: "event")] {
                    var stale = chat
                    stale.messages[1] = changed
                    precondition(!hit.isCurrent(in: [stale]))
                }
                pairs += 1
            }
        }
        print("separator pairs", pairs)
        fflush(stdout)
        var split = WorkspaceChats.Chat(id: root)
        split.messages = [.init(role: "user", content: "turquoise"), .init(role: "assistant", content: "notebook")]
        split.draft = phrase
        split.sendIssue = .unfinished
        var hidden = WorkspaceChats.Chat(id: root.appendingPathComponent("hidden"))
        hidden.messages = [.init(role: "assistant", content: fixture.reply)]
        hidden.readable = false
        let controls = Saved.readable(in: [hidden, split])
        for q in [phrase, "", " \t\r\n\u{a0}", "notebook turquoise"] {
            precondition(Hit.matches(q, in: controls).isEmpty)
        }
        let boundary = "turquoise \t\r\n notebook"
        var literal = WorkspaceChats.Chat(id: root)
        literal.messages = [.init(role: "user", content: boundary),
                            .init(role: "assistant", content: "turquoise pencil, " + boundary)]
        let hits = Hit.matches(phrase, in: Saved.readable(in: [literal]))
        precondition(hits.count == 2 && hits[0].role == "user")
        for hit in hits {
            precondition(hit.range == (hit.content as NSString).range(of: boundary))
        }
        precondition(Hit.matches("turquoiseno", in: Saved.readable(in: [literal])).isEmpty)
        var opened = 0
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            let prefix = String(repeating: "🌿  Visit the pier before lunch\n", count: 42)
            let suffix = String(repeating: "\nReturn home before dark", count: 3)
            var rows = [FirstLocalChatMessage]()
            let variants = gaps.map { fixture.reply.replacingOccurrences(of: "\n", with: $0) } +
                ["Pack the **turquoise**\t notebook"]
            for (i, answer) in variants.enumerated() {
                rows.append(.init(role: "user", content: fixture.prompt))
                rows.append(.init(role: "assistant", content: prefix + "Item \(i) " + answer + suffix))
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
            (NSApp as! WhitespaceApplication).workspace = panel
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
            let all = Hit.matches(phrase, in: Saved.readable(in: store.chats))
            precondition(all.map(\.id.offset) == [1, 3, 5, 7, 9, 11, 13])
            precondition(Hit.matches("notebook turquoise", in: Saved.readable(in: store.chats)).isEmpty)
            precondition(Hit.matches("Only unsent", in: Saved.readable(in: store.chats)).isEmpty)
            for (i, answer) in variants.enumerated() {
                let query = "Item \(i) Pack the " + phrase
                let sheet = try await find(query)
                let buttons = await Task.detached { frames(containing: query, buttonsOnly: true) }.value
                sheet.sendEvent(key(sheet, "\r", 36))
                try await settle()
                if panel.attachedSheet != nil {
                    precondition(buttons.isEmpty)
                    sheet.sendEvent(key(sheet, "\u{1b}", 53))
                    try await settle()
                    continue
                }
                precondition(buttons.count == 1 && view.bounds.size == size)
                let displayed = prefix + "Item \(i) " + answer.replacingOccurrences(of: "**", with: "") + suffix
                let range = NSRange(location: prefix.utf16.count, length: displayed.utf16.count - prefix.utf16.count - suffix.utf16.count)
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
                precondition(rect.maxY <= field.minY)
                let port = scroll.documentVisibleRect
                print("probe", size.width, i, rect.minY, rect.maxY, port.minY, port.maxY)
                fflush(stdout)
                precondition(rect.minY >= port.minY - 1 && rect.maxY <= port.maxY + 1)
                document.scrollToVisible(CGRect(x: 0, y: 0, width: 1, height: 1))
                try await settle()
                precondition(!scroll.documentVisibleRect.intersects(rect), "Unexpected snap back")
                precondition(store.chats.first?.draft == "Still editing" && store.chats.last?.draft == "Only unsent")
                precondition(store.chats.first?.messages[2 * i + 1].content == rows[2 * i + 1].content)
                opened += 1
                print("opened", size.width, i)
                fflush(stdout)
            }
        }
        precondition(pairs == 36 && opened == 14, "Expected 36 matches and 14 native openings")
    }
}
