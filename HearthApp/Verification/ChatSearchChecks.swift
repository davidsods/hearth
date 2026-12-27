import AppKit
import SwiftUI

final class SearchTestApplication: NSApplication {
    weak var workspace: NSWindow?
    override var keyWindow: NSWindow? { workspace?.attachedSheet ?? workspace }
    override var mainWindow: NSWindow? { workspace }
}

extension TranscriptResizeChecks {
    static func verifySearch() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            for index in 0..<10 {
                let folder = index == 0 ? support :
                    support.appendingPathComponent("workspace-chats").appendingPathComponent(UUID().uuidString)
                let title = index == 0 ? fixture.prompt : index == 1 ? "Book club" : "Travel"
                var history = [FirstLocalChatMessage]()
                for turn in 0..<28 {
                    history.append(.init(role: "user", content: turn == 0 ? title : "Day \(turn)"))
                    let reply = turn == 8 && index == 0 ? fixture.reply :
                        turn == 10 && index == 1 ? "Visit the lighthouse" : "Walk by the river."
                    history.append(.init(role: "assistant", content: reply))
                }
                try FirstLocalChatHistory.write(history, to: folder)
                if index == 3 { try Data("malformed secret".utf8).write(to: FirstLocalChatHistory.file(in: folder)) }
            }
            var requests = 0
            let store = WorkspaceChats(support: support, reply: { _ in
                requests += 1
                throw URLError(.timedOut)
            }, guardRoot: nil, python: root, runtime: .init(enabled: { false }))
            store.load()
            precondition(store.chats.count == 10 && store.chats.filter { !$0.readable }.count == 1)
            let original = store.create()!, draft = "Original unsent"
            typealias Hit = MacWorkspace.SearchHit
            var sample = store.chats
            sample[0].draft = "failed secret"
            sample[0].sendIssue = .unsent
            sample.append(.init(id: root, messages: [.init(role: "assistant", content: "hidden secret")], readable: false))
            let saved = MacWorkspace.SavedTranscript.readable(in: sample)
            precondition(Hit.matches("secret", in: saved).isEmpty && Hit.matches("  ", in: saved).isEmpty)
            let duplicates = Hit.matches("Travel", in: saved)
            precondition(duplicates.count == 7 && Set(duplicates.map(\.title)).count == 7)
            let hit = Hit.matches("TURQUOISE", in: saved).first!
            precondition(hit.isCurrent(in: sample))
            sample[0].messages[hit.id.offset] = .init(role: "assistant", content: "Replaced")
            precondition(!hit.isCurrent(in: sample) && !hit.isCurrent(in: []))

            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            let panel = NSPanel(contentRect: NSRect(origin: CGPoint(x: -30000, y: -30000), size: size),
                                styleMask: [.titled, .nonactivatingPanel, .resizable], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            panel.alphaValue = 0
            panel.contentView = view
            (NSApp as! SearchTestApplication).workspace = panel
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
            func visible(_ marker: String) async throws {
                guard let scroll = descendants(NSScrollView.self, in: view).first(where: {
                    $0.bounds.width > 300 && ($0.documentView?.bounds.height ?? 0) > 1000
                }) else { fatalError("Missing transcript") }
                let frames = await Task.detached { Self.frames(containing: marker) }.value
                let port = panel.convertToScreen(scroll.convert(scroll.bounds, to: nil))
                let top = NSScreen.screens[0].frame.maxY - port.maxY
                let relative = frames.map { $0.offsetBy(dx: -port.minX, dy: -top) }
                print(marker, view.bounds.size, relative, port.size)
                precondition(relative.contains { $0.minY >= -1 && $0.maxY <= port.height + 1 && $0.height > 0 })
            }
            try await settle()
            precondition(view.bounds.size == size)
            let field = descendants(NSTextField.self, in: view).first { $0.isEditable }!
            precondition(panel.makeFirstResponder(field))
            try await type(panel, draft)
            precondition(store.chats.last?.draft == draft)
            precondition(field.currentEditor()?.undoManager?.canUndo == true)
            let sheet = try await find("unsent")
            let empty = await Task.detached { Self.frames(containing: "No matching messages") }.value
            precondition(!empty.isEmpty, "draft only")
            sheet.sendEvent(key(sheet, "\r", 36))
            try await settle()
            precondition(panel.attachedSheet === sheet)
            sheet.sendEvent(key(sheet, "\u{1b}", 53))
            try await settle()
            precondition(panel.attachedSheet == nil && field.stringValue == draft, "Cancel")
            precondition(field.currentEditor() === panel.firstResponder, "Composer focus after Cancel")
            func edit(_ action: String, flags: NSEvent.ModifierFlags) async throws {
                let menu = NSMenu()
                let item = menu.addItem(withTitle: action, action: NSSelectorFromString(action), keyEquivalent: "z")
                item.target = panel
                item.keyEquivalentModifierMask = flags
                precondition(menu.performKeyEquivalent(with: key(panel, "z", 6, flags)))
                try await settle()
            }
            try await edit("undo:", flags: .command)
            precondition(field.stringValue.isEmpty && store.chats.last?.draft == "", "Undo after Cancel")
            try await edit("redo:", flags: [.command, .shift])
            precondition(field.stringValue == draft && store.chats.last?.draft == draft)
            for (phrase, marker) in [("turquoise notebook", "turquoise notebook"), ("lighthouse", "lighthouse"),
                                     ("Day 1", "Day 10"), ("Day 17", "Day 17")] {
                let search = try await find(phrase)
                if marker != phrase {
                    search.sendEvent(key(search, "\u{f701}", 125, .function))
                    try await settle()
                }
                search.sendEvent(key(search, "\r", 36))
                try await settle()
                precondition(panel.attachedSheet == nil, "Open")
                try await visible(marker)
            }
            if size.width == 920 {
                panel.setContentSize(NSSize(width: 660, height: 420))
                try await settle()
                try await visible("Day 17")
            }
            _ = try await find("lighthouse")
            store.open(chat: "first", update: "message-17")
            try await settle()
            precondition(panel.attachedSheet == nil && store.target == nil)
            try await visible("turquoise notebook")
            precondition(store.chats.last?.id == original && store.chats.last?.draft == draft && requests == 0)
        }
    }
}
