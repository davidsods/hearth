import Foundation
import Observation

@MainActor @Observable
final class WorkspaceChats {
    enum SendIssue: String {
        case localCheck = "Message not sent. Hearth couldn’t confirm your chat would stay on this Mac. Check that Ollama is running with cloud features off, then try again."
        case unsent = "Your earlier message wasn’t sent. Send it when you’re ready."
        case unfinished = "Hearth couldn’t finish this turn. Try again."
    }

    struct Chat: Identifiable {
        let id: URL
        var messages: [FirstLocalChatMessage] = []
        var draft = ""
        var sending = false
        fileprivate(set) var pendingText: Task<FirstLocalChatMessage, Error>?
        var error: String?
        var sendIssue: SendIssue?
        var readable = true

        var title: String {
            if let content = messages.first(where: { $0.role == "user" })?.content {
                return String(content.split(whereSeparator: \.isWhitespace).joined(separator: " ").prefix(48))
            }
            return "Untitled Chat"
        }

        var canSend: Bool { readable && !sending && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    }

    struct Target: Equatable { let chat: URL; let update: String }
    typealias Reply = ([FirstLocalChatMessage]) async throws -> FirstLocalChatMessage
    let support: URL
    private let reply: Reply
    private let guardRoot: URL?
    private let python: URL
    private let runtime: MacChecks.Runtime
    private var loaded = false
    private(set) var chats: [Chat] = []
    private(set) var error: String?
    private(set) var checks: [String: MacChecks.Check] = [:]
    private(set) var checksRunning = true
    private(set) var target: Target?
    private(set) var checksEnabled = false
    private var directory: URL { support.appendingPathComponent("workspace-chats", isDirectory: true) }

    init(
        support: URL = HearthPaths.shared.appSupportDirectory,
        reply: @escaping Reply = WorkspaceChats.localReply,
        guardRoot: URL? = OllamaService.chatGuardRoot,
        python: URL = OllamaService.chatGuardPython,
        runtime: MacChecks.Runtime = .init()
    ) {
        self.support = support
        self.runtime = runtime
        self.reply = reply
        self.guardRoot = guardRoot
        self.python = python
    }

    func load() {
        guard !loaded else { return }
        loaded = true
        checksEnabled = runtime.enabled()
        let history = read(support)
        if !history.messages.isEmpty || !history.readable { chats.append(history) }
        do {
            let keys: Set<URLResourceKey> = [.creationDateKey, .isDirectoryKey]
            let entries = try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: Array(keys))
            let sessions = entries.compactMap { url -> (URL, Date)? in
                guard UUID(uuidString: url.lastPathComponent) != nil,
                      let values = try? url.resourceValues(forKeys: keys), values.isDirectory == true,
                      FileManager.default.fileExists(atPath: FirstLocalChatHistory.file(in: url).path) else { return nil }
                return (url, values.creationDate ?? .distantPast)
            }
            chats += sessions.sorted { ($0.1, $0.0.path) < ($1.1, $1.0.path) }.map { read($0.0) }
        } catch CocoaError.fileReadNoSuchFile {
            return
        } catch {
            self.error = "Hearth couldn’t open the chat list."
        }
    }

    func create() -> URL? {
        load()
        let id = directory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        do {
            try FirstLocalChatHistory.write([], to: id)
            chats.append(Chat(id: id))
            return id
        } catch {
            self.error = "Hearth couldn’t create a chat."
            return nil
        }
    }

    func setDraft(_ draft: String, in id: URL) {
        guard let index = chats.firstIndex(where: { $0.id == id }) else { return }
        chats[index].draft = draft
    }

    // Only the local, tool-free reply can be discarded. The provider may continue working.
    func stopText(in id: URL, task: Task<FirstLocalChatMessage, Error>) {
        guard let index = chats.firstIndex(where: { $0.id == id }), chats[index].pendingText == task else { return }
        chats[index].pendingText = nil
        chats[index].sending = false
        chats[index].sendIssue = nil
        task.cancel()
    }

    @discardableResult
    func send(in id: URL) async -> Bool {
        guard let index = chats.firstIndex(where: { $0.id == id }), chats[index].canSend else { return false }
        // The watcher can change the flag while the helper runs. Its fallback must stay non-stoppable.
        let checksEnabledAtSend = checksEnabled
        let content = chats[index].draft.trimmingCharacters(in: .whitespacesAndNewlines)
        chats[index].sending = true
        chats[index].error = nil
        do {
            var result: FirstLocalChatMessage
            // A check the helper can't read falls through to ordinary chat, which never claims to schedule anything.
            if checksEnabledAtSend, let answer = try? await runtime.run(["chat": key(id), "action": "say", "text": content]), !answer.isEmpty {
                result = .init(role: "assistant", content: answer)
                await refreshChecks()
            } else {
                let messages = chats[index].messages + [.init(role: "user", content: content)]
                if checksEnabledAtSend {
                    result = try await reply(messages)
                } else {
                    let task = Task { [reply] in try await reply(messages) }
                    chats[index].pendingText = task
                    let outcome = await task.result
                    // A stopped task may finish after a retry. It no longer owns any UI or history.
                    guard chats[index].pendingText == task else { return false }
                    chats[index].pendingText = nil
                    result = try outcome.get()
                }
                // A local reply supersedes setup advice, never another chat’s pending draft.
                for other in chats.indices where other != index && chats[other].sendIssue == .localCheck {
                    chats[other].sendIssue = .unsent
                }
            }
            chats[index].messages = try await FirstLocalChatHistory.save(
                user: content, reply: result, to: id, root: guardRoot, python: python)
            chats[index].sendIssue = nil
            chats[index].draft = ""
            await ConnectionScopes.notify(in: support)
        } catch {
            chats[index].sendIssue = error is OllamaService.UnverifiedRuntime ? .localCheck : .unfinished
        }
        chats[index].sending = false
        return true
    }

    /// A button on the check card. It names the action itself, so the model never decides an approval.
    func act(_ action: MacChecks.Action, in id: URL) async {
        guard let index = chats.firstIndex(where: { $0.id == id }), chats[index].readable, !chats[index].sending else { return }
        chats[index].sending = true
        chats[index].error = nil
        defer { chats[index].sending = false }
        do {
            let answer = try await runtime.run(["chat": key(id), "action": action.rawValue])
            await refreshChecks()
            chats[index].messages = try await FirstLocalChatHistory.save(
                user: action.message, reply: .init(role: "assistant", content: answer), to: id, root: guardRoot, python: python)
        } catch {
            chats[index].error = "Hearth couldn’t change this check. Try again."
        }
    }

    func check(in id: URL) -> MacChecks.Check? { checks[key(id)] }

    func open(chat: String, update: String) {
        load()
        guard let id = chats.first(where: { key($0.id) == chat })?.id else { return }
        target = Target(chat: id, update: update)
    }

    func opened() { target = nil }

    func watchChecks() async {
        while !Task.isCancelled {
            checksEnabled = runtime.enabled()
            if checksEnabled { await refreshChecks() } else { checks = [:] }
            try? await Task.sleep(for: .seconds(5))
        }
    }

    /// Adds each update to its own chat once. The saved message carries the update's id, so a restart can't repeat it.
    func refreshChecks() async {
        load()
        guard let latest = MacChecks.load(in: support) else { return }
        checks = Dictionary(latest.checks.map { ($0.chat, $0) }, uniquingKeysWith: { $1 })
        checksRunning = checks.isEmpty ? true : await runtime.running()
        for update in latest.updates {
            guard let index = chats.firstIndex(where: { key($0.id) == update.chat }) else { continue }
            guard chats[index].readable, let saved = try? FirstLocalChatHistory.read(from: chats[index].id) else {
                MacDelivery.record(.chat, .failed, reason: .chatUnreadable, run: update.run, in: support)
                continue
            }
            guard !saved.contains(where: { $0.update == update.id }) else { continue }
            let messages = saved + [.init(role: "assistant", content: update.text, update: update.id)]
            guard (try? FirstLocalChatHistory.write(messages, to: chats[index].id)) != nil else {
                MacDelivery.record(.chat, .failed, reason: .writeFailed, run: update.run, in: support)
                continue
            }
            chats[index].messages = messages
            MacDelivery.record(.chat, .saved, run: update.run, in: support)
            let outcome = await runtime.notify(support, update)
            MacDelivery.record(.notification, outcome, reason: outcome == .failed ? .macosRefused : nil, run: update.run, in: support)
        }
    }

    private func key(_ id: URL) -> String { id == support ? "first" : id.lastPathComponent }

    private func read(_ id: URL) -> Chat {
        do { return Chat(id: id, messages: try FirstLocalChatHistory.read(from: id)) }
        catch { return Chat(id: id, error: "Hearth couldn’t read this chat.", readable: false) }
    }

    nonisolated static func localReply(_ messages: [FirstLocalChatMessage]) async throws -> FirstLocalChatMessage {
        let model = UserDefaults.standard.string(forKey: FirstLaunch.modelKey)
            ?? EnvConfigStore.configuredModel(at: .shared, environment: ProcessInfo.processInfo.environment)
            ?? MacPreflightService.recommendedModel()
        return try await OllamaService.localReply(model: model, messages: messages)
    }
}
