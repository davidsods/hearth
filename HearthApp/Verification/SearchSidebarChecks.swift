import AppKit
import SwiftUI

final class SidebarApplication: NSApplication {
    weak var workspace: NSWindow?
    override var keyWindow: NSWindow? { workspace?.attachedSheet ?? workspace }
    override var mainWindow: NSWindow? { workspace }
}

@main @MainActor
struct SearchSidebarChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = SidebarApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Sidebar scroll check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    static func descendants<T: NSView>(_ type: T.Type, in view: NSView) -> [T] {
        view.subviews.compactMap { $0 as? T } + view.subviews.flatMap { descendants(type, in: $0) }
    }

    // Ask AX for this process only. Leave the main thread free to service the request.
    nonisolated static func frames(containing marker: String) -> [CGRect] {
        var matches: [CGRect] = []
        func visit(_ element: AXUIElement) {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            let label = attribute("AXDescription") as? String ?? ""
            let value = attribute("AXValue") as? String ?? ""
            if (label.contains(marker) || value.contains(marker)),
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
        var missed: [String] = []
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            for index in 1...24 {
                let dir = support.appendingPathComponent("workspace-chats/\(UUID())")
                var history = [FirstLocalChatMessage]()
                for turn in 0..<24 {
                    let answer = turn == 9 ? "\(fixture.reply) Route \(index)." : "Visit the riverside."
                    history.append(.init(role: "user", content: turn == 0 ? "\(fixture.prompt) \(index)" : "Day \(turn)"))
                    history.append(.init(role: "assistant", content: answer))
                }
                try FirstLocalChatHistory.write(history, to: dir)
            }
            let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                       guardRoot: nil, python: root, runtime: .init(enabled: { false }))
            store.load()
            let original = store.chats.last!
            let draft = "Keep this route for later"
            store.setDraft(draft, in: original.id)
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            let window = NSPanel(contentRect: NSRect(origin: CGPoint(x: -30000, y: -30000), size: size),
                                 styleMask: [.titled, .nonactivatingPanel, .resizable], backing: .buffered, defer: false)
            window.ignoresMouseEvents = true
            window.alphaValue = 0
            window.contentView = view
            (NSApp as! SidebarApplication).workspace = window
            window.orderBack(nil)
            defer { window.orderOut(nil); window.contentView = nil }
            func settle() async throws {
                try await Task.sleep(for: .milliseconds(400))
                view.layoutSubtreeIfNeeded()
                precondition(view.bounds.size == size)
            }
            try await settle()
            guard let rail = descendants(NSScrollView.self, in: view).first(where: {
                $0.bounds.width < 206 && ($0.documentView?.bounds.height ?? 0) > size.height
            }), let document = rail.documentView else { fatalError("Missing scrollable rail") }
            func rows() -> [NSButton] {
                descendants(NSButton.self, in: document).sorted {
                    $0.convert($0.bounds, to: view).minY < $1.convert($1.bounds, to: view).minY
                }
            }
            func frame(_ button: NSButton) -> NSRect { button.convert(button.bounds, to: document) }
            func check(_ row: NSButton, _ stage: String) {
                let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
                view.cacheDisplay(in: view.bounds, to: bitmap)
                let scale = CGFloat(bitmap.pixelsWide) / size.width
                let rect = row.convert(row.bounds, to: view)
                let visible = rail.documentVisibleRect.contains(frame(row))
                let color = visible ? bitmap.colorAt(x: Int((rect.minX + 4) * scale),
                                                       y: Int(rect.midY * scale))?.usingColorSpace(.sRGB) : nil
                let blue = color.map { $0.blueComponent > 0.7 && $0.redComponent < 0.4 } ?? false
                print(size.width, stage, "viewport", rail.documentVisibleRect, "row", frame(row), "highlight", blue)
                fflush(stdout)
                if !visible || !blue { missed.append("\(size.width) \(stage)") }
            }
            func key(_ panel: NSWindow, _ value: String, _ code: UInt16, _ flags: NSEvent.ModifierFlags = []) -> NSEvent {
                NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0,
                                 windowNumber: panel.windowNumber, context: nil, characters: value,
                                 charactersIgnoringModifiers: value, isARepeat: false, keyCode: code)!
            }
            func find(_ phrase: String) async throws -> NSWindow {
                precondition(window.performKeyEquivalent(with: key(window, "f", 3, .command)))
                try await settle()
                guard let sheet = window.attachedSheet else { fatalError("Missing Find in Chats") }
                for letter in phrase { sheet.sendEvent(key(sheet, String(letter), 0)) }
                try await settle()
                precondition((sheet.firstResponder as? NSTextView)?.string == phrase)
                return sheet
            }
            func open(_ chat: WorkspaceChats.Chat, row: Int, stage: String) async throws {
                let answer = chat.messages[19].content
                let sheet = try await find(answer)
                sheet.sendEvent(key(sheet, "\r", 36))
                try await settle()
                precondition(window.attachedSheet == nil)
                let transcript = descendants(NSScrollView.self, in: view).first { $0.bounds.width > 300 }!
                let port = window.convertToScreen(transcript.convert(transcript.bounds, to: nil))
                let top = NSScreen.screens[0].frame.maxY - port.maxY
                let frames = await Task.detached { Self.frames(containing: answer) }.value
                precondition(frames.contains { $0.minY >= top - 1 && $0.maxY <= top + port.height + 1 },
                             "Missing answer \(answer)")
                check(rows()[row], stage)
            }
            precondition(rows().count == 24)
            check(rows()[0], "initial")
            precondition(!rail.documentVisibleRect.intersects(frame(rows()[23])))
            let oldest = store.chats.first!
            try await open(oldest, row: 23, stage: "older")
            // Set up the reverse direction independently, even on a broken baseline.
            document.scrollToVisible(frame(rows()[23]))
            try await settle()
            precondition(!rail.documentVisibleRect.intersects(frame(rows()[0])))
            try await open(original, row: 0, stage: "newer")
            precondition(descendants(NSTextField.self, in: view).contains { $0.stringValue == draft })
            document.scrollToVisible(frame(rows()[23]))
            try await settle()
            let offset = rail.documentVisibleRect
            precondition(!offset.intersects(frame(rows()[0])))
            for phrase in ["absent answer", oldest.messages[19].content] {
                let sheet = try await find(phrase)
                if phrase == "absent answer" {
                    sheet.sendEvent(key(sheet, "\r", 36))
                    try await settle()
                    precondition(window.attachedSheet === sheet)
                }
                sheet.sendEvent(key(sheet, "\u{1b}", 53))
                try await settle()
                precondition(window.attachedSheet == nil && rail.documentVisibleRect == offset)
                precondition(descendants(NSTextField.self, in: view).contains { $0.stringValue == draft })
            }
            try await open(original, row: 0, stage: "same chat")
            document.scrollToVisible(frame(rows()[23]))
            try await settle()
            descendants(NSButton.self, in: view).first { $0.keyEquivalent == "n" }!.performClick(nil)
            try await settle()
            precondition(rows().count == 25 && store.chats.last!.messages.isEmpty)
            check(rows()[0], "new chat")
            precondition(store.chats[23].draft == draft && store.chats[0].draft.isEmpty)
        }
        precondition(missed.isEmpty, "Hidden or unhighlighted rows: \(missed)")
    }
}
