import AppKit
import SwiftUI

final class FocusProbe: NSView {
    override var acceptsFirstResponder: Bool { true }
}

@main @MainActor
struct StopReplyChecks {
    struct Fixture: Decodable {
        let prompt, other, reply: String
    }

    struct StreamingFixture: Decodable {
        let prompt, lateChunk, copiedText: String
        let chunks: [String]
        let chunkDelayMs, firstWordDeadlineMs: Int
    }

    static var guardRoot: URL { URL(fileURLWithPath: CommandLine.arguments[3]) }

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

    static func configureReplyFlags(stop: Bool, pendingMessage: Bool) {
        // These checks share an executable name across runs. Keep their flags in memory.
        let defaults = UserDefaults.standard
        var arguments = defaults.volatileDomain(forName: UserDefaults.argumentDomain)
        arguments[WorkspaceChats.stopReplyFlag] = stop
        arguments["hearth.macChatPendingMessage.enabled"] = pendingMessage
        defaults.setVolatileDomain(arguments, forName: UserDefaults.argumentDomain)
    }

    static func verify() async throws {
        let input = FileHandle.standardInput.readDataToEndOfFile()
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        if CommandLine.arguments.last == "streaming" {
            let fixture = try JSONDecoder().decode(StreamingFixture.self, from: input)
            try await verifyStreaming(fixture, root: root)
            return
        }
        let fixture = try JSONDecoder().decode(Fixture.self, from: input)
        try await verifyFlagOff(fixture, root: root)
        configureReplyFlags(stop: true, pendingMessage: false)
        try await verifyStop(fixture, root: root, lateFailure: false)
        try await verifyStop(fixture, root: root, lateFailure: true)
        try await verifyStop(fixture, root: root, lateFailure: false, afterRetry: true)
        try await verifyStop(fixture, root: root, lateFailure: true, afterRetry: true)
        try await verifyHelperFallback(fixture, root: root)
    }

    static func verifyStreaming(_ fixture: StreamingFixture, root: URL) async throws {
        precondition(fixture.chunks.count == 3 && (1...2000).contains(fixture.firstWordDeadlineMs))
        configureReplyFlags(stop: true, pendingMessage: true)
        var requests = 0
        var firstChunk: ContinuousClock.Instant?
        var releaseNext: CheckedContinuation<Void, Never>?
        var releaseStop: CheckedContinuation<Void, Never>?
        var releaseFinal: CheckedContinuation<Void, Never>?
        let store = WorkspaceChats(support: root.appendingPathComponent("streaming"),
            reply: { _ in fatalError("Synthetic text must use the injected source") },
            syntheticReply: { messages, emit in
                precondition(messages.map(\.content) == [fixture.prompt])
                requests += 1
                let attempt = requests
                try await Task.sleep(for: .milliseconds(fixture.chunkDelayMs))
                if attempt == 1 { firstChunk = .now }
                emit(fixture.chunks[0])
                if attempt == 1 { await withCheckedContinuation { releaseNext = $0 } }
                try await Task.sleep(for: .milliseconds(fixture.chunkDelayMs))
                emit(fixture.chunks[1])
                if attempt == 1 {
                    // Deliberately ignore cancellation and send another chunk after the retry begins.
                    await withCheckedContinuation { releaseStop = $0 }
                    emit(fixture.lateChunk)
                } else {
                    await withCheckedContinuation { releaseFinal = $0 }
                    emit(fixture.chunks[2])
                }
            }, guardRoot: guardRoot, python: URL(fileURLWithPath: CommandLine.arguments[2]),
            runtime: .init(enabled: { false }))
        let origin = store.create()!
        let other = store.create()!
        var copied: [String] = []
        var workspace = MacWorkspace(store: store, connectionStatus: { _, _ in fatalError("Permission") })
        workspace.writeReply = { copied.append($0); return true }
        let view = NSHostingView(rootView: workspace)
        let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                             styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        window.contentView = view
        window.ignoresMouseEvents = true
        NSApp.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        window.orderFront(nil)
        defer { window.orderOut(nil); window.contentView = nil }

        func attribute(_ selector: String, of node: NSObject) -> Any? {
            let method = NSSelectorFromString(selector)
            guard node.responds(to: method) else { return nil }
            return node.perform(method)?.takeUnretainedValue()
        }
        func accessibleNode(containing text: String, in node: NSObject, button: Bool = false,
                            exact: Bool = false) -> NSObject? {
            let labels = ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"]
            if (!button || attribute("accessibilityRole", of: node) as? String == "AXButton"),
               labels.contains(where: {
                   guard let label = attribute($0, of: node) as? String else { return false }
                   return exact ? label == text : label.contains(text)
               }) {
                return node
            }
            for child in attribute("accessibilityChildren", of: node) as? [NSObject] ?? [] {
                if let match = accessibleNode(containing: text, in: child, button: button, exact: exact) { return match }
            }
            return nil
        }
        func renderedMarkdown(in node: NSView) -> Bool {
            if let text = node as? NSTextView, text.string == fixture.copiedText { return true }
            return node.subviews.contains { renderedMarkdown(in: $0) }
        }
        func waitFor(_ description: String, until deadline: ContinuousClock.Instant = .now + .seconds(4),
                     _ ready: () -> Bool) async throws {
            while ContinuousClock.now < deadline {
                view.layoutSubtreeIfNeeded()
                if ready() { return }
                try await Task.sleep(for: .milliseconds(10))
            }
            fatalError("Streaming check timed out: \(description)")
        }
        func press(_ label: String) async throws {
            try await waitFor("\(label) available") { accessibleNode(containing: label, in: view, button: true) != nil }
            let button = accessibleNode(containing: label, in: view, button: true)!
            let action = NSSelectorFromString("accessibilityPerformPress")
            precondition(button.responds(to: action))
            _ = button.perform(action)
        }

        store.open(chat: origin.lastPathComponent, update: "latest")
        try await waitFor("origin selected") { store.target == nil && field(in: view) != nil }
        store.setDraft(fixture.prompt, in: origin)
        let stopped = Task { await store.send(in: origin) }
        try await waitFor("first chunk emitted") { releaseNext != nil }
        try await waitFor("first words visible", until: firstChunk! + .milliseconds(fixture.firstWordDeadlineMs)) {
            accessibleNode(containing: fixture.chunks[0], in: view) != nil
        }
        let bubble = store.chats[0].streamedReply!.id
        precondition(store.chats[0].draft.isEmpty)
        releaseNext!.resume()
        let partial = fixture.chunks.prefix(2).joined()
        try await waitFor("growing reply visible") {
            releaseStop != nil && accessibleNode(containing: partial, in: view) != nil
        }
        precondition(store.chats[0].streamedReply?.id == bubble && store.chats[0].messages.isEmpty)
        precondition(store.chats[1].streamedReply == nil && store.chats[1].messages.isEmpty)
        precondition(accessibleNode(containing: "Copy reply", in: view) == nil)

        try await press("Stop waiting")
        try await waitFor("Stop ends the send") { !store.chats[0].sending }
        precondition(store.chats[0].draft == fixture.prompt && store.chats[0].canSend)
        precondition(store.chats[0].stoppedReplies[0]?.first?.text == partial)
        try await waitFor("stopped reply visible") { accessibleNode(containing: "Stopped", in: view) != nil }
        precondition(accessibleNode(containing: partial, in: view) != nil)
        let before = try FirstLocalChatHistory.read(from: origin)
        precondition(before.isEmpty)

        let retry = Task { await store.send(in: origin) }
        try await waitFor("retry streaming") { releaseFinal != nil }
        releaseStop!.resume()
        let acceptedStoppedTurn = await stopped.value
        precondition(!acceptedStoppedTurn && store.chats[0].streamedReply?.text == partial)
        precondition(store.chats[0].stoppedReplies[0]?.first?.text == partial)
        precondition(accessibleNode(containing: fixture.lateChunk, in: view) == nil)
        releaseFinal!.resume()
        let completed = await retry.value
        precondition(completed && store.chats[0].streamedReply == nil && store.chats[0].draft.isEmpty)
        let history = try FirstLocalChatHistory.read(from: origin)
        precondition(history.map(\.content) == [fixture.prompt, fixture.chunks.joined()])
        try await waitFor("completed Markdown replaces the stopped preview") {
            renderedMarkdown(in: view)
                && accessibleNode(containing: "Stopped", in: view) == nil
                && accessibleNode(containing: partial, in: view, exact: true) == nil
                && accessibleNode(containing: "Hearth, \(partial)", in: view, exact: true) == nil
        }
        precondition(store.chats[0].stoppedReplies.isEmpty)
        try await press("Copy reply, message 2")
        try await waitFor("full reply copied") { copied == [fixture.copiedText] }
        store.open(chat: other.lastPathComponent, update: "latest")
        try await waitFor("other chat hides the reply") {
            store.target == nil && accessibleNode(containing: fixture.chunks[0], in: view) == nil
        }
    }

    static func verifyStop(_ fixture: Fixture, root: URL, lateFailure: Bool,
                           afterRetry: Bool = false) async throws {
        enum ReplyFailure: Error { case unavailable }
        let support = root.appendingPathComponent(UUID().uuidString)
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
        }, guardRoot: guardRoot, python: URL(fileURLWithPath: CommandLine.arguments[2]),
           runtime: .init(enabled: { false }))
        let first = store.create()!
        let second = store.create()!
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 760, height: 480),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        let workspace = MacWorkspace(store: store, connectionStatus: { _, _ in fatalError("Permission") })
        let view = NSHostingView(rootView: workspace)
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
        func start(_ id: URL, _ draft: String) async throws {
            try await select(id)
            focus().insertText(draft, replacementRange: NSRange(location: 0, length: 0))
            try await settle()
            try await pressReturn(shift: false)
            precondition(pending[draft] != nil)
        }
        try await start(first, fixture.prompt)
        try await start(second, fixture.other)
        try await select(first)
        let key = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command,
            timestamp: 0, windowNumber: window.windowNumber, context: nil, characters: ".",
            charactersIgnoringModifiers: ".", isARepeat: false, keyCode: 47)!
        let stopped = store.chats[0].pendingText!
        let enabled = button().isEnabled
        let handled = window.performKeyEquivalent(with: key)
        for _ in 0..<6 where store.chats[0].sending { try await settle() }
        try await settle()
        precondition(enabled && handled && !store.chats[0].sending, "No active Stop or Command-period")
        precondition(cancelled.wait(timeout: .now()) == .success)
        precondition(store.chats[0].draft == fixture.prompt && store.chats[0].canSend)
        precondition(store.chats[1].sending && store.chats[1].draft == fixture.other)
        precondition(field(in: view)?.isEnabled == true)
        guard let editor = window.firstResponder as? NSTextView, editor.delegate as AnyObject? === field(in: view) else {
            fatalError("Stop did not leave the composer as first responder")
        }
        editor.insertText(" people", replacementRange: NSRange(location: editor.string.utf16.count, length: 0))
        try await settle()
        let corrected = fixture.prompt + " people"
        try await pressReturn(shift: false)
        precondition(pending[corrected] != nil)
        store.stopText(in: first, task: stopped)
        precondition(store.chats[0].pendingText != nil && store.chats[0].pendingText != stopped)
        let retry = store.chats[0].pendingText!
        if !lateFailure && !afterRetry {
            let probe = FocusProbe(frame: NSRect(x: 0, y: 0, width: 4, height: 4))
            view.addSubview(probe)
            precondition(window.makeFirstResponder(probe) && window.firstResponder === probe)
            pending.removeValue(forKey: fixture.prompt)!.resume()
            try await settle()
            precondition(store.chats[0].sending && store.chats[0].messages.isEmpty && store.chats[0].sendIssue == nil)
            precondition(store.chats[0].draft == corrected && button().isEnabled)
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
            pending.removeValue(forKey: fixture.prompt)!.resume(throwing: ReplyFailure.unavailable)
            guard case .failure(let error) = await stopped.result, error is ReplyFailure else {
                fatalError("Expected an ordinary late reply failure")
            }
            try await settle()
            let current = store.chats[0]
            precondition(current.sending && current.pendingText == retry && current.draft == corrected)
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
        precondition(turns == [fixture.prompt, fixture.other, corrected])
        for (chat, text) in zip(store.chats, [corrected, fixture.other]) {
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
                pending.removeValue(forKey: fixture.prompt)!.resume(throwing: ReplyFailure.unavailable)
                guard case .failure(let error) = await stopped.result, error is ReplyFailure else {
                    fatalError("Expected an ordinary late reply failure")
                }
            } else {
                pending.removeValue(forKey: fixture.prompt)!.resume()
                _ = await stopped.result
            }
            try await settle()
            let current = store.chats[0]
            precondition(window.firstResponder === probe, "A stale result after the retry moved focus")
            precondition(current.draft == fresh && !current.sending && current.pendingText == nil)
            precondition(current.sendIssue == nil && current.error == nil)
            precondition(current.messages.map(\.content) == [corrected, fixture.reply])
            let history = try FirstLocalChatHistory.read(from: first)
            precondition(history.map(\.content) == [corrected, fixture.reply])
            probe.removeFromSuperview()
        }
    }

    static func verifyFlagOff(_ fixture: Fixture, root: URL) async throws {
        // Default-off: a pending tool-free reply exposes no Stop task.
        configureReplyFlags(stop: false, pendingMessage: false)
        var release: CheckedContinuation<Void, Never>?
        let store = WorkspaceChats(support: root.appendingPathComponent(UUID().uuidString),
            reply: { _ in
                await withCheckedContinuation { release = $0 }
                return .init(role: "assistant", content: fixture.reply)
            }, guardRoot: guardRoot, python: URL(fileURLWithPath: CommandLine.arguments[2]),
            runtime: .init(enabled: { false }))
        let id = store.create()!
        store.setDraft(fixture.prompt, in: id)
        let send = Task { await store.send(in: id) }
        while release == nil { await Task.yield() }
        precondition(store.chats[0].sending && store.chats[0].pendingText == nil, "Stop is on without its flag")
        release!.resume()
        _ = await send.value
        precondition(store.chats[0].messages.count == 2)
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
                }, guardRoot: guardRoot, python: URL(fileURLWithPath: CommandLine.arguments[2]),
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
