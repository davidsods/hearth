import AppKit
import SwiftUI

@main @MainActor
struct ComposerReturnChecks {
    struct Fixture: Decodable {
        let prompt, other, reply: String
        let checkAutofill: Bool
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
        var turns: [String] = []
        let store = WorkspaceChats(support: support, reply: { messages in
            turns.append(messages.last!.content)
            return .init(role: "assistant", content: fixture.reply)
        }, guardRoot: root.appendingPathComponent("chat-guards"), python: URL(fileURLWithPath: CommandLine.arguments[2]),
           runtime: .init(enabled: { false }))
        let first = store.create()!
        let second = store.create()!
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
        func focus() -> NSTextView {
            guard let control = field(in: view), window.makeFirstResponder(control),
                  let editor = window.firstResponder as? NSTextView else { fatalError("No composer editor") }
            return editor
        }
        func type(_ string: String, into editor: NSTextView) async throws {
            for letter in string {
                let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                    windowNumber: window.windowNumber, context: nil, characters: String(letter),
                    charactersIgnoringModifiers: String(letter), isARepeat: false, keyCode: 0)!
                editor.keyDown(with: event)
            }
            try await settle()
        }
        func pressReturn(shift: Bool) async throws {
            let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: shift ? [.shift] : [],
                timestamp: 0, windowNumber: window.windowNumber, context: nil, characters: "\r",
                charactersIgnoringModifiers: "\r", isARepeat: false, keyCode: 36)!
            window.sendEvent(event)
            try await settle()
        }
        func sendButton(in node: NSView, beside field: NSRect) -> NSButton? {
            if let button = node as? NSButton {
                let frame = button.convert(button.bounds, to: nil)
                if frame.midX > field.maxX && frame.maxY > field.minY && frame.minY < field.maxY {
                    return button
                }
            }
            for child in node.subviews {
                if let button = sendButton(in: child, beside: field) { return button }
            }
            return nil
        }

        try await settle()
        let lines = fixture.prompt.components(separatedBy: "\n")
        precondition(lines.count == 2)
        var expected: [String] = []
        for (id, title) in [(first, lines[0]), (second, fixture.other)] {
            try await select(id)
            let editor = focus()
            if fixture.checkAutofill {
                precondition(editor.contentType == NSTextContentType(rawValue: "hearth.chatMessage"),
                             "Expected explicit chat content type, got \(String(describing: editor.contentType))")
                precondition(!editor.isAutomaticTextCompletionEnabled, "Automatic text completion is enabled")
            }
            try await type(title, into: editor)
            precondition(editor.string == title, "Typing failed")
            if fixture.checkAutofill {
                precondition(store.chats.first(where: { $0.id == id })?.draft == title, "Typing did not update the draft")
                precondition(window.childWindows?.isEmpty != false && editor.candidateListTouchBarItem == nil,
                             "A text suggestion accessory is attached while typing")
            }
            try await pressReturn(shift: true)
            let prefix = title + "\n"
            precondition(turns == expected, "Shift-Return submitted a partial draft")
            precondition(window.firstResponder === editor, "Lost focus")
            precondition(editor.string == prefix, "Missing newline: \(editor.string.debugDescription), \(title)")
            let current = store.chats.first { $0.id == id }!
            precondition(current.draft == prefix && !current.sending && current.messages.isEmpty)
            try await type(lines[1], into: editor)
            let prompt = prefix + lines[1]
            precondition(editor.string == prompt && turns == expected)
            if id == first {
                try await pressReturn(shift: false)
            } else {
                let control = field(in: view)!
                let frame = control.convert(control.bounds, to: nil)
                guard let button = sendButton(in: view, beside: frame), button.isEnabled else {
                    fatalError("No enabled Send control beside the composer")
                }
                button.performClick(nil)
            }
            expected.append(prompt)
            for _ in 0..<30 {
                try await settle()
                if store.chats.first(where: { $0.id == id })?.messages.count == 2 { break }
            }
            let saved = store.chats.first { $0.id == id }!
            precondition(turns == expected && saved.draft.isEmpty && !saved.sending)
            precondition(saved.messages.map(\.role) == ["user", "assistant"])
            precondition(saved.messages.map(\.content) == [prompt, fixture.reply])
        }
    }
}
