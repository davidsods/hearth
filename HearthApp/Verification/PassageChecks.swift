import AppKit
import SwiftUI

final class PassageApplication: NSApplication {
    weak var workspace: NSWindow?
    override var keyWindow: NSWindow? { workspace?.attachedSheet ?? workspace }
    override var mainWindow: NSWindow? { workspace }
}

@main @MainActor
struct PassageChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = PassageApplication.shared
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
            try FirstLocalChatHistory.write([.init(role: "user", content: fixture.prompt),
                                             .init(role: "assistant", content: fixture.reply)], to: support)
            let styled = "🍂 **Tour**\n" + fixture.reply.replacingOccurrences(of: "beacon", with: "**lantern**")
            let folder = support.appendingPathComponent("workspace-chats/\(UUID())")
            try FirstLocalChatHistory.write([.init(role: "user", content: "Second trip"),
                                             .init(role: "assistant", content: styled)], to: folder)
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
            (NSApp as! PassageApplication).workspace = panel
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
            for phrase in ["beacon", "Day 32", "Day 1 walk", "lantern before"] {
                let formatted = phrase == "lantern before"
                let displayed = formatted ? styled.replacingOccurrences(of: "**", with: "") : fixture.reply
                let sheet = try await find(phrase)
                let buttons = await Task.detached { frames(containing: phrase, buttonsOnly: true) }.value
                precondition(buttons.count == (phrase.hasPrefix("Day") ? 2 : 1))
                if phrase == "Day 32" {
                    let frame = buttons.max { $0.midY < $1.midY }!
                    let point = sheet.convertPoint(fromScreen: CGPoint(x: frame.midX, y: NSScreen.screens[0].frame.maxY - frame.midY))
                    func mouse(_ type: NSEvent.EventType) -> NSEvent {
                        NSEvent.mouseEvent(with: type, location: point, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                           windowNumber: sheet.windowNumber, context: nil, eventNumber: 1, clickCount: 1, pressure: 1)!
                    }
                    NSApp.postEvent(mouse(.leftMouseUp), atStart: false)
                    sheet.sendEvent(mouse(.leftMouseDown))
                } else {
                    if phrase.hasPrefix("Day") {
                        sheet.sendEvent(key(sheet, "\u{f701}", 125, .function))
                        try await settle()
                    }
                    sheet.sendEvent(key(sheet, "\r", 36))
                }
                try await settle()
                precondition(panel.attachedSheet == nil && view.bounds.size == size)
                let scroll = descendants(NSScrollView.self, in: view).first { $0.bounds.width > 300 }!
                let document = scroll.documentView!
                let range = (displayed as NSString).range(of: phrase)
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
                print("probe", size.width, phrase, rect.minY, rect.maxY, "viewport", port.minY, port.maxY)
                fflush(stdout)
                if rect.minY < port.minY - 1 || rect.maxY > port.maxY + 1 { failures += 1 }
                if size.width == 660 {
                    let y = phrase == "Day 1 walk" ? document.bounds.maxY - 1 : 0
                    document.scrollToVisible(CGRect(x: 0, y: y, width: 1, height: 1))
                    try await settle()
                    precondition(!scroll.documentVisibleRect.intersects(rect), "Unexpected snap back")
                }
                precondition(store.chats.first?.draft == "Still editing" && store.chats.last?.draft == "Only unsent")
            }
        }
        precondition(failures == 0, "Missing passages \(failures)")
    }
}
