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

    struct StreamingFixture: Decodable {
        let prompt, lateChunk, copiedText: String
        let chunks: [String]
        let chunkDelayMs, firstWordDeadlineMs: Int
    }

    struct OllamaStreamFixture: Decodable {
        let prompt, finalChunk, promptExcerpt, blockedPromptReply: String
        let mock_reply: String
        let chunks: [String]
        let promptSplit: Int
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

    static func containsTranscript(_ text: String, in view: NSView) -> Bool {
        if let field = view as? NSTextField, !field.isEditable, field.stringValue == text { return true }
        return view.subviews.contains { containsTranscript(text, in: $0) }
    }

    static func attribute(_ selector: String, of node: NSObject) -> Any? {
        let method = NSSelectorFromString(selector)
        guard node.responds(to: method) else { return nil }
        return node.perform(method)?.takeUnretainedValue()
    }
    static func accessibleNode(containing text: String, in node: NSObject, button: Bool = false,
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

    static func configureReplyFlags(stop: Bool? = nil, pendingMessage: Bool? = nil) {
        // These checks share an executable name across runs. Keep their flags in memory.
        let defaults = UserDefaults.standard
        var arguments = defaults.volatileDomain(forName: UserDefaults.argumentDomain)
        arguments[WorkspaceChats.stopReplyFlag] = stop.map { $0 as Any }
        arguments["hearth.macChatPendingMessage.enabled"] = pendingMessage.map { $0 as Any }
        defaults.setVolatileDomain(arguments, forName: UserDefaults.argumentDomain)
    }

    static func verify() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        if CommandLine.arguments.last == "checks-on" {
            try await verifyChecksOn(root: root)
            return
        }
        let input = FileHandle.standardInput.readDataToEndOfFile()
        if CommandLine.arguments.last == "ollama-stream" {
            let fixture = try JSONDecoder().decode(OllamaStreamFixture.self, from: input)
            try await verifyOllamaStream(fixture, root: root)
            return
        }
        if CommandLine.arguments.last == "streaming" {
            let fixture = try JSONDecoder().decode(StreamingFixture.self, from: input)
            try await verifyStreaming(fixture, root: root)
            return
        }
        let fixture = try JSONDecoder().decode(Fixture.self, from: input)
        configureReplyFlags()
        try await verifyStop(fixture, root: root, lateFailure: false)
        try await verifyStop(fixture, root: root, lateFailure: true)
        try await verifyStop(fixture, root: root, lateFailure: false, afterRetry: true)
        try await verifyStop(fixture, root: root, lateFailure: true, afterRetry: true)
        configureReplyFlags(pendingMessage: false)
        try await verifyStop(fixture, root: root, lateFailure: false, pendingEnabled: false)
        configureReplyFlags(stop: false)
        try await verifyStop(fixture, root: root, lateFailure: false, stopEnabled: false)
        configureReplyFlags()
        try await verifyHelperFallback(fixture, root: root)
    }

    static func verifyOllamaStream(_ fixture: OllamaStreamFixture, root: URL) async throws {
        let defaults = UserDefaults.standard
        let domain = UserDefaults.argumentDomain
        let original = defaults.volatileDomain(forName: domain)
        defer { defaults.setVolatileDomain(original, forName: domain) }
        configureReplyFlags(stop: true, pendingMessage: true)

        func frame(_ content: String, done: Bool = false) throws -> Data {
            try JSONSerialization.data(withJSONObject: [
                "message": ["role": "assistant", "content": content], "done": done,
            ]) + Data([0x0a])
        }
        let partial = try fixture.chunks.reduce(into: Data()) { $0.append(try frame($1)) }
        let complete = partial + (try frame(fixture.finalChunk, done: true))

        func check(name: String, stream: Bool?, body: Data, expected: String? = nil, cancel: Bool = false,
                   remote: Bool = false, cloud: Bool = false) async throws {
            var arguments = defaults.volatileDomain(forName: domain)
            arguments[OllamaService.macOllamaStreamingFlag] = stream.map { $0 as Any }
            arguments[OllamaService.macLocalClockFlag] = true
            defaults.setVolatileDomain(arguments, forName: domain)
            let python = URL(fileURLWithPath: CommandLine.arguments[2])
            var release: CheckedContinuation<Void, Never>?
            var replyFailure: Error?
            let store = WorkspaceChats(support: root.appendingPathComponent(name), reply: { messages in
                do {
                    return try await OllamaService.localReply(model: "synthetic", messages: messages, request: { path, payload in
                        switch path {
                        case "show":
                            return Data((remote ? #"{"model_info":{},"remote_host":"https://model.invalid"}"#
                                                : #"{"model_info":{}}"#).utf8)
                        case "status":
                            return Data((cloud ? #"{"cloud":{"disabled":false}}"# : #"{"cloud":{"disabled":true}}"#).utf8)
                        case "chat":
                            precondition(!remote && !cloud, "Unverified runtime received a chat request")
                            precondition(payload?["stream"] as? Bool == (stream ?? false),
                                         "Chat did not use the selected Ollama transport")
                            let sent = payload?["messages"] as? [[String: String]]
                            precondition(sent?.first?["content"]?.contains(fixture.promptExcerpt) == true)
                            precondition(sent?.last == ["role": "user", "content": fixture.prompt])
                            await withCheckedContinuation { release = $0 }
                            return body
                        default: fatalError("Unexpected Ollama endpoint")
                        }
                    }, guardRoot: guardRoot, python: python,
                       clock: { (Date(timeIntervalSince1970: 0), TimeZone(secondsFromGMT: 0)!) })
                } catch {
                    replyFailure = error
                    throw error
                }
            }, guardRoot: guardRoot, python: python, runtime: .init(enabled: { false }))

            let id = store.create()!
            store.setDraft(fixture.prompt, in: id)
            let send = Task { await store.send(in: id) }
            if !remote && !cloud {
                try await waitUntil { release != nil }
                let waiting = try FirstLocalChatHistory.read(from: id)
                precondition(waiting.isEmpty && store.chats[0].messages.isEmpty && store.chats[0].streamedReply == nil)
                if cancel { store.stopText(in: id, task: store.chats[0].pendingText!) }
                release!.resume()
            }
            _ = await send.value
            let saved = try FirstLocalChatHistory.read(from: id)
            let chat = store.chats[0]
            precondition(!chat.sending && chat.streamedReply == nil)
            if let expected {
                precondition(replyFailure == nil && chat.sendIssue == nil)
                precondition(saved.map(\.role) == ["user", "assistant"])
                precondition(saved.map(\.content) == [fixture.prompt, expected])
                precondition(chat.messages.map(\.content) == saved.map(\.content))
            } else {
                precondition(saved.isEmpty && chat.messages.isEmpty && chat.draft == fixture.prompt)
                if cancel {
                    precondition(replyFailure is CancellationError && chat.stopped)
                } else if remote || cloud {
                    precondition(replyFailure is OllamaService.UnverifiedRuntime && chat.sendIssue == .localCheck)
                } else {
                    precondition(replyFailure != nil && chat.sendIssue == .unfinished)
                }
            }
        }

        try await check(name: "guarded", stream: true, body: complete, expected: fixture.mock_reply)
        let first = fixture.promptExcerpt.prefix(fixture.promptSplit)
        let rest = fixture.promptExcerpt.dropFirst(fixture.promptSplit)
        let leak = try frame(String(first)) + frame(String(rest), done: true)
        try await check(name: "prompt-leak", stream: true, body: leak, expected: fixture.blockedPromptReply)
        let standardReply = Data(#"{"message":{"role":"assistant","content":"A seed grows."}}"#.utf8)
        try await check(name: "default-off", stream: nil, body: standardReply, expected: "A seed grows.")
        try await check(name: "explicit-off", stream: false, body: standardReply, expected: "A seed grows.")
        try await check(name: "remote-model", stream: true, body: complete, remote: true)
        try await check(name: "cloud-enabled", stream: true, body: complete, cloud: true)
        try await check(name: "cancelled", stream: true, body: complete, cancel: true)
        try await check(name: "malformed", stream: true, body: partial + Data("broken frame\n".utf8) + frame("", done: true))
        try await check(name: "incomplete", stream: true, body: partial)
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

        try await press("Stop")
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
            precondition(!renderedLines().contains("Stop"), "Stop was visible with its preference off")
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
        try await waitUntil("the edited retry") { pending[corrected] != nil }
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

    static func waitUntil(_ description: String = "the native workspace",
                          timeout: Duration = .seconds(3), _ condition: () -> Bool) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now + timeout
        while !condition() {
            precondition(clock.now < deadline, "Timed out waiting for \(description)")
            try await Task.sleep(for: .milliseconds(10))
        }
    }

    static func verifyChecksOn(root: URL) async throws {
        configureReplyFlags()
        let data = root.appendingPathComponent("data")
        try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
        try ConnectionScopes(calendar: .init(id: "synthetic", label: "Test calendar")).save(in: root)
        let python = URL(fileURLWithPath: CommandLine.arguments[2])
        let vet = "Remind me to call the vet tomorrow at 3 pm"
        let calendar = "Give me a heads-up the night before if my first meeting starts before 9 AM."
        var classified: CheckedContinuation<Void, Never>?
        var submitted: CheckedContinuation<Void, Never>?
        func helper(_ payload: [String: String], at: String = "2030-01-07T10:00", deliverReminders: Bool = false) async throws -> String {
            var input = payload
            input["at"] = at
            var environment = ProcessInfo.processInfo.environment.merging([
                "HEARTH_DATA_DIR": data.path, "HEARTH_NB_CONNECTION_SCOPES": "1",
            ]) { _, value in value }
            if deliverReminders { environment["HEARTH_NB_MAC_CHECKS_ENABLED"] = "1" }
            let output = try await MacChecks.output(executable: python,
                arguments: ["-m", "hearth_nb_dev.eval.mac_experience_driver"],
                environment: environment, directory: root, input: JSONEncoder().encode(input))
            return try JSONDecoder().decode(DaemonManager.MacCheckReply.self, from: output).reply
        }
        let defaults = UserDefaults.standard
        var arguments = defaults.volatileDomain(forName: UserDefaults.argumentDomain)
        arguments[MacWorkspace.flag] = true
        defaults.setVolatileDomain(arguments, forName: UserDefaults.argumentDomain)
        let daemon = DaemonManager(paths: HearthPaths(support: root))
        func make() -> WorkspaceChats {
            WorkspaceChats(support: root, reply: { _ in fatalError("Unexpected late fallback") },
                guardRoot: guardRoot, python: python, runtime: .init(enabled: { daemon.macChecksEnabled }, running: { true },
                    run: { payload in
                        let response = try await helper(payload)
                        if payload["text"] == vet {
                            await withCheckedContinuation { classified = $0 }
                        }
                        if payload["action"] == "submit" {
                            await withCheckedContinuation { submitted = $0 }
                        }
                        return response
                    }))
        }
        let store = make()
        let origin = store.create()!, other = store.create()!
        let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                             styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        let view = NSHostingView(rootView: MacWorkspace(store: store, connectionStatus: { _, _ in fatalError("Permission") }))
        window.contentView = view
        window.ignoresMouseEvents = true
        NSApp.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        window.orderFront(nil)
        defer { window.orderOut(nil); window.contentView = nil }
        store.open(chat: origin.lastPathComponent, update: "latest")
        try await waitUntil("the origin composer") {
            view.layoutSubtreeIfNeeded()
            return store.target == nil && field(in: view)?.isEnabled == true
        }
        store.setDraft(vet, in: origin)
        let started = ContinuousClock.now
        let send = Task { await store.send(in: origin) }
        try await waitUntil("the Stop button with default checks", timeout: .seconds(1)) {
            view.layoutSubtreeIfNeeded()
            return accessibleNode(containing: "Stop", in: view, button: true, exact: true) != nil
        }
        precondition(ContinuousClock.now - started < .seconds(1))
        try await waitUntil("vet reminder classification", timeout: .seconds(10)) { classified != nil }
        let key = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command,
            timestamp: 0, windowNumber: window.windowNumber, context: nil, characters: ".",
            charactersIgnoringModifiers: ".", isARepeat: false, keyCode: 47)!
        precondition(window.performKeyEquivalent(with: key), "Command-period did not stop classification")
        try await waitUntil("the restored editable draft") { field(in: view)?.stringValue == vet && field(in: view)?.isEnabled == true }
        classified!.resume()
        let finished = await send.value
        let history = try FirstLocalChatHistory.read(from: origin)
        precondition(!finished && history.isEmpty && store.savedCheck(in: origin) == nil)
        _ = try await helper(["action": "tick"], at: "2030-01-08T15:01", deliverReminders: true)
        guard let scheduled = MacChecks.load(in: root) else { fatalError("The scheduler did not publish its results") }
        precondition(scheduled.updates.isEmpty, "The stopped reminder fired")
        store.setDraft(calendar, in: origin)
        let change = Task { await store.send(in: origin) }
        try await waitUntil("the saved calendar check", timeout: .seconds(10)) { submitted != nil }
        precondition(window.performKeyEquivalent(with: key), "Command-period did not reach the submitted turn")
        store.open(chat: other.lastPathComponent, update: "latest")
        submitted!.resume()
        let reconciled = await change.value
        precondition(reconciled && store.check(in: origin)?.state == .proposed && store.check(in: other) == nil)
        let reopened = make()
        await reopened.refreshChecks()
        precondition(reopened.check(in: origin)?.state == .proposed && reopened.check(in: other) == nil)
        await store.act(.approve, in: origin)
        await reopened.refreshChecks()
        precondition(reopened.savedCheck(in: origin)?.state == .on, "Existing approval did not activate the saved check")
    }

    static func verifyHelperFallback(_ fixture: Fixture, root: URL) async throws {
        // Stop remains available throughout classification and ordinary reply fallback.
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
            try await waitUntil { helper != nil }
            precondition(checks.checksEnabled && checks.chats[0].pendingText != nil)
            if disableDuringHelper {
                enabled = false
                let watcher = Task { await checks.watchChecks() }
                try await waitUntil { !checks.checksEnabled }
                watcher.cancel()
                await watcher.value
            }
            helper!.resume(returning: "")
            try await waitUntil { release != nil }
            precondition(checks.chats[0].sending && checks.chats[0].pendingText != nil,
                         "Stop disappeared during reply fallback")
            release!.resume()
            _ = await send.value
            precondition(checks.chats[0].messages.count == 2)
        }
    }
}
