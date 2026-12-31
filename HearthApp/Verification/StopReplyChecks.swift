import AppKit
import PDFKit
import SwiftUI

final class FocusProbe: NSView {
    override var acceptsFirstResponder: Bool { true }
}

@main @MainActor
struct StopReplyChecks {
    struct Fixture: Decodable {
        let prompt, other, reply: String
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

    static func containsTranscript(_ text: String, in view: NSView) -> Bool {
        if let field = view as? NSTextField, !field.isEditable, field.stringValue == text { return true }
        return view.subviews.contains { containsTranscript(text, in: $0) }
    }

    static func verify() async throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let defaults = UserDefaults.standard
        let pendingFlag = "hearth.macChatPendingMessage.enabled"
        defaults.removeObject(forKey: WorkspaceChats.stopReplyFlag)
        defaults.removeObject(forKey: pendingFlag)
        try await verifyStop(fixture, root: root, lateFailure: false)
        try await verifyStop(fixture, root: root, lateFailure: true)
        try await verifyStop(fixture, root: root, lateFailure: false, afterRetry: true)
        try await verifyStop(fixture, root: root, lateFailure: true, afterRetry: true)
        defaults.set(false, forKey: pendingFlag)
        try await verifyStop(fixture, root: root, lateFailure: false, pendingEnabled: false)
        defaults.removeObject(forKey: pendingFlag)
        defaults.set(false, forKey: WorkspaceChats.stopReplyFlag)
        try await verifyStop(fixture, root: root, lateFailure: false, stopEnabled: false)
        defaults.removeObject(forKey: WorkspaceChats.stopReplyFlag)
        try await verifyHelperFallback(fixture, root: root)
    }

    static func verifyStop(_ fixture: Fixture, root: URL, lateFailure: Bool,
                           afterRetry: Bool = false, pendingEnabled: Bool = true, stopEnabled: Bool = true) async throws {
        enum ReplyFailure: Error { case unavailable }
        let support = root.appendingPathComponent(UUID().uuidString)
        let prompt = "Bearer synthetic-workspace-token-673\n" + fixture.prompt
        let guarded = "Bearer <REDACTED>\n" + fixture.prompt
        var turns: [String] = []
        var pending: [String: CheckedContinuation<Void, Error>] = [:]
        let cancelled = DispatchSemaphore(value: 0)
        let store = WorkspaceChats(support: support, reply: { messages in
            let text = messages.last!.content
            turns.append(text)
            try await withTaskCancellationHandler {
                try await withCheckedThrowingContinuation { pending[text] = $0 }
            } onCancel: { cancelled.signal() }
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
        func button() -> NSButton {
            let field = field(in: view)!
            return sendButton(in: view, beside: field.convert(field.bounds, to: nil))!
        }
        // Read the rendered labels from this offscreen workspace without a system AX session.
        func renderedLines() -> [String] {
            view.layoutSubtreeIfNeeded()
            guard let text = PDFDocument(data: view.dataWithPDF(inside: view.bounds))?.string else {
                fatalError("Could not read the rendered workspace")
            }
            return text.components(separatedBy: .newlines)
        }
        func start(_ id: URL, _ draft: String, clickSend: Bool = false) async throws {
            try await select(id)
            focus().insertText(draft, replacementRange: NSRange(location: 0, length: 0))
            try await settle()
            if clickSend {
                precondition(button().isEnabled)
                button().performClick(nil)
                try await settle()
            } else {
                try await pressReturn(shift: false)
            }
            try await waitUntil { pending[draft] != nil }
        }
        try await start(first, prompt, clickSend: !lateFailure && !afterRetry)
        let historyWhileWaiting = try FirstLocalChatHistory.read(from: first)
        precondition(historyWhileWaiting.isEmpty)
        precondition(store.chats[0].pendingMessage == (pendingEnabled ? guarded : nil),
                     "Expected guarded pending text when the preference is unset")
        if pendingEnabled {
            try await waitUntil {
                view.layoutSubtreeIfNeeded()
                return containsTranscript(guarded, in: view)
            }
        } else {
            precondition(!containsTranscript(guarded, in: view))
        }
        precondition(!containsTranscript(prompt, in: view))
        precondition(field(in: view)?.stringValue == (pendingEnabled ? "" : prompt),
                     "The composer should clear only when pending messages are enabled")
        if !stopEnabled {
            precondition(!button().isEnabled && store.chats[0].pendingText == nil)
            pending.removeValue(forKey: prompt)!.resume()
            try await waitUntil { !store.chats[0].sending }
            let history = try FirstLocalChatHistory.read(from: first)
            precondition(history.map(\.content) == [guarded, fixture.reply])
            return
        }
        try await start(second, fixture.other)
        try await select(first)
        let key = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command,
            timestamp: 0, windowNumber: window.windowNumber, context: nil, characters: ".",
            charactersIgnoringModifiers: ".", isARepeat: false, keyCode: 47)!
        let stop = button()
        precondition(stop.isEnabled && !stop.isHiddenOrHasHiddenAncestor, "No visible Stop button")
        let stopped = store.chats[0].pendingText!
        if !lateFailure && !afterRetry {
            stop.performClick(nil)
        } else {
            precondition(window.performKeyEquivalent(with: key), "Command-period did not stop the reply")
        }
        try await waitUntil { !store.chats[0].sending && field(in: view)?.isEnabled == true }
        try await settle()
        precondition(renderedLines().contains("Stopped"), "The workspace did not confirm Stop")
        precondition(!containsTranscript(guarded, in: view))
        precondition(cancelled.wait(timeout: .now()) == .success)
        precondition(store.chats[0].draft == prompt && store.chats[0].canSend)
        precondition(store.chats[1].sending && store.chats[1].draft == (pendingEnabled ? "" : fixture.other))
        guard let editor = window.firstResponder as? NSTextView, editor.delegate as AnyObject? === field(in: view) else {
            fatalError("Stop did not leave the composer as first responder")
        }
        precondition(editor.string == prompt)
        editor.insertText(" people", replacementRange: NSRange(location: editor.string.utf16.count, length: 0))
        try await settle()
        let corrected = prompt + " people"
        let saved = guarded + " people"
        try await pressReturn(shift: false)
        precondition(pending[corrected] != nil)
        store.stopText(in: first, task: stopped)
        precondition(store.chats[0].pendingText != nil && store.chats[0].pendingText != stopped)
        let retry = store.chats[0].pendingText!
        if !lateFailure && !afterRetry {
            let probe = FocusProbe(frame: NSRect(x: 0, y: 0, width: 4, height: 4))
            view.addSubview(probe)
            precondition(window.makeFirstResponder(probe) && window.firstResponder === probe)
            pending.removeValue(forKey: prompt)!.resume()
            try await settle()
            precondition(store.chats[0].sending && store.chats[0].messages.isEmpty && store.chats[0].sendIssue == nil)
            precondition(store.chats[0].draft == (pendingEnabled ? "" : corrected) && button().isEnabled)
            precondition(window.firstResponder === probe, "A late result from a stopped request moved focus")
            probe.removeFromSuperview()
        }
        let third = store.create()!
        try await select(third)
        let otherEditor = focus()
        otherEditor.insertText("Keep this draft", replacementRange: NSRange(location: 0, length: 0))
        try await settle()
        _ = window.performKeyEquivalent(with: key)
        try await settle()
        precondition(cancelled.wait(timeout: .now()) == .timedOut)
        if lateFailure && !afterRetry {
            pending.removeValue(forKey: prompt)!.resume(throwing: ReplyFailure.unavailable)
            guard case .failure(let error) = await stopped.result, error is ReplyFailure else {
                fatalError("Expected an ordinary late reply failure")
            }
            try await settle()
            let current = store.chats[0]
            precondition(current.sending && current.pendingText == retry && current.draft == (pendingEnabled ? "" : corrected))
            precondition(current.messages.isEmpty && current.sendIssue == nil && current.error == nil)
            let history = try FirstLocalChatHistory.read(from: first)
            precondition(history.isEmpty)
            precondition(store.chats[2].draft == "Keep this draft" && window.firstResponder === otherEditor)
            precondition(otherEditor.string == "Keep this draft")
        }
        pending.removeValue(forKey: fixture.other)!.resume()
        pending.removeValue(forKey: corrected)!.resume()
        for _ in 0..<30 {
            try await settle()
            if !store.chats[0].sending && !store.chats[1].sending { break }
        }
        precondition(window.firstResponder === otherEditor && otherEditor.string == "Keep this draft")
        precondition(turns == [prompt, fixture.other, corrected])
        for (chat, text) in zip(store.chats, [saved, fixture.other]) {
            let history = try FirstLocalChatHistory.read(from: chat.id)
            precondition(!chat.sending && chat.pendingText == nil && chat.sendIssue == nil && chat.error == nil)
            precondition(history.map(\.role) == ["user", "assistant"])
            precondition(history.map(\.content) == [text, fixture.reply])
            precondition(chat.messages.map(\.content) == [text, fixture.reply] && chat.draft.isEmpty)
        }
        if afterRetry {
            // The stopped request settles only after the retry finished, with its chat selected and editable.
            try await select(first)
            let fresh = "Fresh draft"
            focus().insertText(fresh, replacementRange: NSRange(location: 0, length: 0))
            try await settle()
            let probe = FocusProbe(frame: NSRect(x: 0, y: 0, width: 4, height: 4))
            view.addSubview(probe)
            precondition(window.makeFirstResponder(probe) && window.firstResponder === probe)
            precondition(field(in: view)?.isEnabled == true && !store.chats[0].sending)
            if lateFailure {
                pending.removeValue(forKey: prompt)!.resume(throwing: ReplyFailure.unavailable)
                guard case .failure(let error) = await stopped.result, error is ReplyFailure else {
                    fatalError("Expected an ordinary late reply failure")
                }
            } else {
                pending.removeValue(forKey: prompt)!.resume()
                _ = await stopped.result
            }
            try await settle()
            let current = store.chats[0]
            precondition(window.firstResponder === probe, "A stale result after the retry moved focus")
            precondition(current.draft == fresh && !current.sending && current.pendingText == nil)
            precondition(current.sendIssue == nil && current.error == nil)
            precondition(current.messages.map(\.content) == [saved, fixture.reply])
            let history = try FirstLocalChatHistory.read(from: first)
            precondition(history.map(\.content) == [saved, fixture.reply])
            probe.removeFromSuperview()
        }
    }

    static func waitUntil(_ condition: () -> Bool) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now + .seconds(3)
        while !condition() {
            precondition(clock.now < deadline, "Timed out waiting for the native workspace")
            try await Task.sleep(for: .milliseconds(10))
        }
    }

    static func verifyHelperFallback(_ fixture: Fixture, root: URL) async throws {
        // Even if the helper falls through to a text response, checks-enabled turns stay outside Stop.
        for disableDuringHelper in [false, true] {
            var enabled = true
            var helper: CheckedContinuation<String, Never>?
            var release: CheckedContinuation<Void, Never>?
            let checks = WorkspaceChats(support: root.appendingPathComponent(UUID().uuidString),
                reply: { _ in
                    await withCheckedContinuation { release = $0 }
                    return .init(role: "assistant", content: fixture.reply)
                }, guardRoot: root.appendingPathComponent("chat-guards"), python: URL(fileURLWithPath: CommandLine.arguments[2]),
                runtime: .init(enabled: { enabled }, running: { false }, run: { _ in
                    await withCheckedContinuation { helper = $0 }
                }))
            let id = checks.create()!
            checks.setDraft(fixture.other, in: id)
            let send = Task { await checks.send(in: id) }
            while helper == nil { await Task.yield() }
            precondition(checks.checksEnabled && checks.chats[0].pendingText == nil)
            if disableDuringHelper {
                enabled = false
                let watcher = Task { await checks.watchChecks() }
                while checks.checksEnabled { await Task.yield() }
                watcher.cancel()
                await watcher.value
            }
            helper!.resume(returning: "")
            while release == nil { await Task.yield() }
            precondition(checks.chats[0].sending && checks.chats[0].pendingText == nil,
                         "A turn that attempted the helper exposed Stop during fallback")
            release!.resume()
            _ = await send.value
            precondition(checks.chats[0].messages.count == 2)
        }
    }
}
