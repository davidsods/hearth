import AppKit
import SwiftUI

@main @MainActor
struct ComposerUndoDraftChecks {
    struct Fixture: Decodable {
        let prompt, suffix, prior, reply: String
    }

    enum Journey: String {
        case emptyReturn, emptySend, partial, redo, edit
    }

    struct Failure: Error, CustomStringConvertible {
        let description: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let menu = NSMenu()
        let edit = NSMenu(title: "Edit")
        menu.addItem(withTitle: "Edit", action: nil, keyEquivalent: "").submenu = edit
        // The app uses the standard Edit menu. Resolve these actions via the key window.
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        app.mainMenu = menu
        Task { @MainActor in
            do {
                try await verify()
                exit(0)
            } catch {
                FileHandle.standardError.write(Data("\(error)\n".utf8))
                exit(1)
            }
        }
        app.run()
    }

    static func first<T>(in view: NSView, matching: (T) -> Bool) -> T? {
        if let candidate = view as? T, matching(candidate) { return candidate }
        for child in view.subviews {
            if let candidate = first(in: child, matching: matching) { return candidate }
        }
        return nil
    }

    static func wait(_ label: @autoclosure () -> String, until ready: () -> Bool) async throws {
        let deadline = ContinuousClock.now + .seconds(5)
        while !ready() {
            guard ContinuousClock.now < deadline else { throw Failure(description: label()) }
            try await Task.sleep(for: .milliseconds(10))
        }
    }

    static func nextMainQueueTurn() async {
        await withCheckedContinuation { continuation in
            DispatchQueue.main.async { continuation.resume() }
        }
    }

    static func verify() async throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let journey = Journey(rawValue: CommandLine.arguments[3])!
        var requests: [String] = []
        let store = WorkspaceChats(support: root.appendingPathComponent(journey.rawValue), reply: { messages in
            requests.append(messages.last!.content)
            return .init(role: "assistant", content: fixture.reply)
        }, guardRoot: root.appendingPathComponent("chat-guards"), python: URL(fileURLWithPath: CommandLine.arguments[2]),
           runtime: .init(enabled: { false }))
        let prior = store.create()!
        let chat = store.create()!
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 760, height: 480),
                              styleMask: [.titled], backing: .buffered, defer: false)
        let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
        window.contentView = view
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        defer { window.orderOut(nil) }

        func field() -> NSTextField? { first(in: view) { (control: NSTextField) in control.isEditable } }
        func button() -> NSButton? {
            guard let field = field() else { return nil }
            let bounds = field.convert(field.bounds, to: nil)
            return first(in: view) { (control: NSButton) in
                let frame = control.convert(control.bounds, to: nil)
                return frame.midX > bounds.maxX && frame.maxY > bounds.minY && frame.minY < bounds.maxY
            }
        }
        func saved(_ id: URL) -> WorkspaceChats.Chat { store.chats.first { $0.id == id }! }

        try await wait("The composer window did not become key (active: \(NSApp.isActive), visible: \(window.isVisible))") {
            window.isKeyWindow
        }
        try await wait("The composer controls did not render") {
            view.layoutSubtreeIfNeeded()
            return field() != nil && button() != nil
        }

        func focus(_ id: URL) async throws -> NSTextView {
            store.open(chat: id.lastPathComponent, update: "latest")
            try await wait("The selected chat did not render (key: \(window.isKeyWindow), pending navigation: \(store.target != nil))") {
                view.layoutSubtreeIfNeeded()
                return window.isKeyWindow && store.target == nil && field() != nil && button() != nil
            }
            guard let field = field(), window.makeFirstResponder(field),
                  let editor = window.firstResponder as? NSTextView, editor.isFieldEditor else {
                throw Failure(description: "No focused composer field editor")
            }
            return editor
        }

        func key(_ characters: String, code: UInt16, modifiers: NSEvent.ModifierFlags = []) throws {
            guard window.isKeyWindow, (window.firstResponder as? NSTextView)?.isFieldEditor == true else {
                throw Failure(description: "Lost composer keyboard focus")
            }
            let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: modifiers,
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber, context: nil,
                characters: characters, charactersIgnoringModifiers: characters, isARepeat: false, keyCode: code)!
            NSApp.sendEvent(event)
        }

        func type(_ text: String) throws {
            // Key codes for the ANSI letter keys, in alphabetical order.
            let codes: [UInt16] = [0, 11, 8, 2, 14, 3, 5, 4, 34, 38, 40, 37, 46,
                                   45, 31, 35, 12, 15, 1, 17, 32, 9, 13, 7, 16, 6]
            for letter in text {
                let code = letter == " " ? 49 : codes[Int(letter.asciiValue! - 97)]
                try key(String(letter), code: code)
            }
        }

        func snapshot(_ label: String, _ editor: NSTextView, _ id: URL) {
            print("\(journey.rawValue) \(label): editor=\(editor.string.debugDescription) draft=\(saved(id).draft.debugDescription) Send=\(String(describing: button()?.isEnabled)) requests[\(requests.count)]=\(requests)")
            fflush(stdout)
        }

        func check(_ label: String, _ expected: String, in editor: NSTextView, chat id: URL) async throws {
            // Check the editor separately so a routing failure cannot masquerade as a stale draft.
            snapshot(label, editor, id)
            guard editor.string == expected else { throw Failure(description: "\(label) did not reach the editor") }
            try await wait("\(label) left a stale draft or incorrect Send state") {
                saved(id).draft == expected && button()?.isEnabled == !expected.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            }
            snapshot("\(label) settled", editor, id)
        }

        if journey == .edit {
            let priorEditor = try await focus(prior)
            try type(fixture.prior)
            try await check("prior typed", fixture.prior, in: priorEditor, chat: prior)
        }
        let editor = try await focus(chat)
        try await check("initial", "", in: editor, chat: chat)
        if journey == .edit {
            try key("z", code: 6, modifiers: .command)
            try await check("Undo after switching chats", "", in: editor, chat: chat)
        }
        try type(fixture.prompt)
        try await check("typed", fixture.prompt, in: editor, chat: chat)

        let expectedDraft: String
        switch journey {
        case .emptyReturn, .emptySend, .redo:
            try key("z", code: 6, modifiers: .command)
            try await check("Undo", "", in: editor, chat: chat)
            if journey == .redo {
                try key("Z", code: 6, modifiers: [.command, .shift])
                try await check("Redo", fixture.prompt, in: editor, chat: chat)
                expectedDraft = fixture.prompt
            } else {
                expectedDraft = ""
            }
        case .partial:
            // Start a second native typing group so Undo has a prefix to retain.
            editor.breakUndoCoalescing()
            try type(fixture.suffix)
            try await check("extended", fixture.prompt + fixture.suffix, in: editor, chat: chat)
            try key("z", code: 6, modifiers: .command)
            try await check("partial Undo", fixture.prompt, in: editor, chat: chat)
            expectedDraft = fixture.prompt
        case .edit:
            try type(fixture.suffix)
            expectedDraft = fixture.prompt + fixture.suffix
            try await check("edited", expectedDraft, in: editor, chat: chat)
        }

        if journey == .emptyReturn {
            try key("\r", code: 36)
        } else {
            guard let send = button() else { throw Failure(description: "No Send control") }
            send.performClick(nil)
        }
        let payload = expectedDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        let transcript = payload.isEmpty ? [] : [payload, fixture.reply]
        if !payload.isEmpty {
            try await wait("Send did not complete") { saved(chat).messages.count == 2 && !saved(chat).sending }
        }
        await nextMainQueueTurn()
        snapshot("after submission attempt", editor, chat)
        guard requests == (payload.isEmpty ? [] : [payload]),
              saved(chat).draft.isEmpty, saved(chat).messages.map(\.content) == transcript,
              try FirstLocalChatHistory.read(from: chat).map(\.content) == transcript else {
            throw Failure(description: "Submission did not match the editor and saved transcript")
        }
        if journey == .edit {
            let priorEditor = try await focus(prior)
            try await check("prior revisited", fixture.prior, in: priorEditor, chat: prior)
            try key("z", code: 6, modifiers: .command)
            try await check("prior after Undo", fixture.prior, in: priorEditor, chat: prior)
            guard try FirstLocalChatHistory.read(from: prior).isEmpty, requests == [payload] else {
                throw Failure(description: "The prior draft was submitted")
            }
        }
    }
}
