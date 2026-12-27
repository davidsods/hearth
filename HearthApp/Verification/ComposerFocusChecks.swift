import AppKit
import SwiftUI

@main @MainActor
struct ComposerFocusChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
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

    static func newButton(in view: NSView) -> NSButton? {
        if let button = view as? NSButton, button.keyEquivalent == "n" { return button }
        for child in view.subviews {
            if let button = newButton(in: child) { return button }
        }
        return nil
    }

    static func verify() async throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        for seeded in [false, true] {
            let support = root.appendingPathComponent(UUID().uuidString)
            if seeded {
                try FirstLocalChatHistory.write([.init(role: "user", content: fixture.prompt),
                                                 .init(role: "assistant", content: fixture.reply)], to: support)
            }
            let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                       guardRoot: nil, python: root, runtime: .init(enabled: { false }))
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 760, height: 480),
                                  styleMask: [.borderless], backing: .buffered, defer: false)
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            window.contentView = view
            func settle() async throws {
                try await Task.sleep(for: .milliseconds(300))
                view.layoutSubtreeIfNeeded()
                precondition(!window.isVisible)
            }
            func editor() -> NSTextView {
                guard let control = field(in: view), let current = window.firstResponder as? NSTextView,
                      current.isFieldEditor, control.currentEditor() === current else {
                    fatalError("No composer focus after New Chat, seeded: \(seeded), chats: \(store.chats.count)")
                }
                return current
            }
            func create() async throws {
                newButton(in: view)!.performClick(nil)
                try await settle()
                precondition(editor().string.isEmpty)
            }
            func type(_ text: String) async throws {
                for letter in text {
                    let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                        windowNumber: window.windowNumber, context: nil, characters: String(letter),
                        charactersIgnoringModifiers: String(letter), isARepeat: false, keyCode: 0)!
                    window.sendEvent(event)
                }
                try await settle()
                precondition(editor().string == text && store.chats.last?.draft == text)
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
            if seeded {
                precondition(window.makeFirstResponder(field(in: view)!))
                try await settle()
            } else {
                try await create()
            }
            let old = store.chats.last!.id
            let draft = "Add twelve blue tulips"
            try await type(draft)
            try await create()
            let new = store.chats.last!.id
            precondition(new != old && !store.chats.last!.canSend)
            try await type("New route")
            precondition(editor().undoManager?.canUndo == true)
            try await command()
            // As in HEA-556, inspect the native editor before the binding republishes.
            precondition(editor().string.isEmpty && field(in: view)?.stringValue == "")
            precondition(store.chats.first?.draft == draft && store.chats.last!.draft != draft)
            try await command(redo: true)
            precondition(editor().string == "New route" && store.chats.last!.draft == "New route")
            precondition(store.chats.first?.draft == draft && store.chats.first?.messages.count == (seeded ? 2 : 0))
            precondition(store.chats.last!.messages.isEmpty && !store.chats.last!.sending)
        }
    }
}
