import AppKit
import SwiftUI

@main @MainActor
struct ComposerUndoChecks {
    struct Fixture: Decodable {
        let title, other, reply, a, b: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Composer check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    static func field(in view: NSView) -> NSTextField? {
        if let control = view as? NSTextField, control.isEditable { return control }
        for child in view.subviews {
            if let control = field(in: child) { return control }
        }
        return nil
    }

    static func verify() async throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let support = root.appendingPathComponent(UUID().uuidString)
        for title in [fixture.title, fixture.other] {
            let chat = support.appendingPathComponent("workspace-chats/\(UUID())")
            try FirstLocalChatHistory.write([.init(role: "user", content: title),
                                             .init(role: "assistant", content: fixture.reply)], to: chat)
        }
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                   guardRoot: nil, python: root, runtime: .init(enabled: { false }))
        let empty = store.create()!
        let a = store.chats.first { $0.title == fixture.title }!.id
        let b = store.chats.first { $0.title == fixture.other }!.id
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 760, height: 480),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
        window.contentView = view
        func settle() async throws {
            try await Task.sleep(for: .milliseconds(170))
            view.layoutSubtreeIfNeeded()
            precondition(!window.isVisible)
        }
        func select(_ id: URL) async throws {
            store.open(chat: id.lastPathComponent, update: "latest")
            try await settle()
            precondition(store.target == nil)
        }
        func verifyDraft(_ id: URL, _ expected: String) {
            guard let chat = store.chats.first(where: { $0.id == id }) else { fatalError("Missing chat") }
            precondition(chat.draft == expected && chat.canSend == !expected.isEmpty)
            // Undo may mutate the field editor before the binding publishes an update.
            precondition(field(in: view)?.stringValue == expected, "Navigation imported another draft")
            if let editor = window.firstResponder as? NSTextView {
                precondition(editor.string == expected)
            }
        }
        func focus() -> NSTextView {
            guard let control = field(in: view), window.makeFirstResponder(control),
                  let editor = window.firstResponder as? NSTextView else { fatalError("No composer editor") }
            return editor
        }
        func type(_ string: String) async throws {
            let editor = focus()
            for letter in string {
                let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                    windowNumber: window.windowNumber, context: nil, characters: String(letter),
                    charactersIgnoringModifiers: String(letter), isARepeat: false, keyCode: 0)!
                editor.keyDown(with: event)
            }
            try await settle()
        }
        func command(redo: Bool = false) async throws {
            let flags: NSEvent.ModifierFlags = redo ? [.command, .shift] : [.command]
            let menu = NSMenu()
            // Route the key equivalent only to this hidden window, never to the desktop.
            let action = redo ? #selector(UndoManager.redo) : #selector(UndoManager.undo)
            let item = menu.addItem(withTitle: redo ? "Redo" : "Undo", action: action, keyEquivalent: "z")
            item.keyEquivalentModifierMask = flags
            menu.autoenablesItems = false
            guard let manager = window.firstResponder?.undoManager else { fatalError("Missing undo manager") }
            item.target = manager
            let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0,
                windowNumber: window.windowNumber, context: nil, characters: redo ? "Z" : "z",
                charactersIgnoringModifiers: "z", isARepeat: false, keyCode: 6)!
            precondition(menu.performKeyEquivalent(with: event))
            try await settle()
        }
        try await settle()
        try await select(a)
        try await type(fixture.a)
        verifyDraft(a, fixture.a)
        try await select(b)
        verifyDraft(b, "")
        try await type(fixture.b)
        verifyDraft(b, fixture.b)

        for (id, expected) in [(a, fixture.a), (empty, ""), (b, fixture.b), (a, fixture.a)] {
            try await select(id)
            verifyDraft(id, expected)
            try await command()
            verifyDraft(id, expected)
            _ = focus()
            try await command()
            verifyDraft(id, expected)
            try await command(redo: true)
            verifyDraft(id, expected)
        }

        // A real edit in one chat must still support ordinary undo and redo.
        try await select(empty)
        try await type("x")
        verifyDraft(empty, "x")
        try await command()
        precondition(field(in: view)?.stringValue == "")
        try await command(redo: true)
        verifyDraft(empty, "x")
        try await command()
        try await select(a)
        _ = focus()
        try await command(redo: true)
        verifyDraft(a, fixture.a)
    }
}
