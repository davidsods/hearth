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
        var pendingMessage: String?
        var sending = false
        fileprivate var stoppableReply: (task: Task<FirstLocalChatMessage, Error>, draftToRestore: String?)?
        var pendingText: Task<FirstLocalChatMessage, Error>? { stoppableReply?.task }
        var error: String?
        var sendIssue: SendIssue?
        var readable = true
        var archived = false

        var title: String {
            if let content = messages.first(where: { $0.role == "user" })?.content {
                return String(content.split(whereSeparator: \.isWhitespace).joined(separator: " ").prefix(48))
            }
            return "Untitled Chat"
        }

        var canSend: Bool { readable && !sending && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }

        var archiveIssue: String? {
            if sending { return "Wait for this chat to finish before archiving it." }
            if !draft.isEmpty { return "Finish or clear the draft before archiving this chat." }
            if !readable || messages.isEmpty { return "Only chats with readable history can be archived." }
            return nil
        }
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
    static let archiveFlag = "hearth.macChatArchive.enabled"
    let archiveEnabled = UserDefaults.standard.bool(forKey: archiveFlag)
    private let pendingMessageEnabled = UserDefaults.standard.bool(forKey: "hearth.macChatPendingMessage.enabled")
    static let stopReplyFlag = "hearth.macChatStopReply.enabled"
    let stopReplyEnabled = UserDefaults.standard.bool(forKey: stopReplyFlag)
    var activeChats: [Chat] { archiveEnabled ? chats.filter { !$0.archived } : chats }
    var archivedChats: [Chat] { archiveEnabled ? chats.filter(\.archived) : [] }
    private var listError: String?
    private var creationError: String?
    private var archiveError: String?
    var error: String? {
        let errors = [archiveError, creationError, listError].compactMap { $0 }
        return errors.isEmpty ? nil : errors.joined(separator: "\n")
    }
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
            listError = "Hearth couldn’t open the chat list."
        }
    }

    func create() -> URL? {
        load()
        let id = directory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        do {
            try FirstLocalChatHistory.write([], to: id)
            chats.append(Chat(id: id))
            creationError = nil
            return id
        } catch {
            creationError = "Hearth couldn’t create a chat."
            return nil
        }
    }

    func setDraft(_ draft: String, in id: URL) {
        guard let index = chats.firstIndex(where: { $0.id == id }) else { return }
        chats[index].draft = draft
    }

    func setArchived(_ archived: Bool, in id: URL) -> Bool {
        guard archiveEnabled, let index = chats.firstIndex(where: { $0.id == id }) else { return false }
        archiveError = nil
        if chats[index].archived == archived { return true }
        if archived, let issue = chats[index].archiveIssue {
            archiveError = issue
            return false
        }
        do {
            let marker = archiveMarker(in: id)
            if archived {
                try Data().write(to: marker, options: .atomic)
            } else {
                try FileManager.default.removeItem(at: marker)
            }
            chats[index].archived = archived
            return true
        } catch {
            archiveError = archived ? "Hearth couldn’t archive this chat. Try again."
                                    : "Hearth couldn’t restore this chat. Try again."
            return false
        }
    }

    // Only the local, tool-free reply can be discarded. The provider may continue working.
    func stopText(in id: URL, task: Task<FirstLocalChatMessage, Error>) {
        guard let index = chats.firstIndex(where: { $0.id == id }),
              let pending = chats[index].stoppableReply, pending.task == task else { return }
        chats[index].stoppableReply = nil
        chats[index].pendingMessage = nil
        if let draft = pending.draftToRestore, chats[index].draft.isEmpty { chats[index].draft = draft }
        chats[index].sending = false
        chats[index].sendIssue = nil
        task.cancel()
    }

    @discardableResult
    func send(in id: URL) async -> Bool {
        guard let index = chats.firstIndex(where: { $0.id == id }), chats[index].canSend else { return false }
        // The watcher can change the flag while the helper runs. Its fallback must stay non-stoppable.
        let checksEnabledAtSend = checksEnabled
        let draft = chats[index].draft
        let content = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        chats[index].sending = true
        chats[index].error = nil
        do {
            if pendingMessageEnabled {
                chats[index].draft = ""
                chats[index].pendingMessage = try await OllamaService.guardText(content, root: guardRoot, python: python)
            }
            var result: FirstLocalChatMessage
            // A check the helper can't read falls through to ordinary chat, which never claims to schedule anything.
            if checksEnabledAtSend, let answer = try? await runtime.run(["chat": key(id), "action": "say", "text": content]), !answer.isEmpty {
                result = .init(role: "assistant", content: answer)
                await refreshChecks()
            } else {
                let messages = chats[index].messages + [.init(role: "user", content: content)]
                // Stop is default-off, and never offered once the checks helper has been involved.
                if checksEnabledAtSend || !stopReplyEnabled {
                    result = try await reply(messages)
                } else {
                    let task = Task { [reply] in try await reply(messages) }
                    chats[index].stoppableReply = (task, pendingMessageEnabled ? draft : nil)
                    let outcome = await task.result
                    // A stopped task may finish after a retry. It no longer owns any UI or history.
                    guard chats[index].pendingText == task else { return false }
                    chats[index].stoppableReply = nil
                    result = try outcome.get()
                }
                // A local reply supersedes setup advice, never another chat’s pending draft.
                for other in chats.indices where other != index && chats[other].sendIssue == .localCheck {
                    chats[other].sendIssue = .unsent
                }
            }
            chats[index].messages = try await FirstLocalChatHistory.save(
                user: content, reply: result, to: id, root: guardRoot, python: python)
            chats[index].pendingMessage = nil
            chats[index].sendIssue = nil
            if !pendingMessageEnabled { chats[index].draft = "" }
            await ConnectionScopes.notify(in: support)
        } catch {
            chats[index].pendingMessage = nil
            if pendingMessageEnabled, chats[index].draft.isEmpty { chats[index].draft = draft }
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

    /// Reads the saved check for this chat from disk, not the in-memory cache.
    func savedCheck(in id: URL) -> MacChecks.Check? {
        MacChecks.load(in: support)?.checks.first { $0.chat == key(id) }
    }

    func requestArchive(_ id: URL, chatTitle: String, onArchived: @escaping () -> Void) -> ArchiveActiveCheckPrompt? {
        guard archiveEnabled else { return nil }

        let archive = {
            if self.setArchived(true, in: id) { onArchived() }
        }
        guard let check = savedCheck(in: id) else {
            archive()
            return nil
        }
        switch check.state {
        case .proposed, .on, .paused:
            return ArchiveActiveCheckPrompt(
                message: "\(chatTitle) has an Early-meeting check. Archiving moves this chat to Archived Chats and the check keeps its current state.",
                actions: [
                    .init(title: "Cancel", isCancel: true, perform: {}),
                    .init(title: "Archive Chat", isCancel: false, perform: archive),
                ])
        }
    }

    struct ArchiveActiveCheckPrompt {
        struct Action {
            let title: String
            let isCancel: Bool
            let perform: @MainActor () -> Void
        }

        static let title = "Archive this chat?"
        let message: String
        let actions: [Action]
    }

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

    // Keep the history path and chat key stable for background checks and their notifications.
    private func archiveMarker(in id: URL) -> URL { id.appendingPathComponent("workspace-archived") }

    private func read(_ id: URL) -> Chat {
        let archived = FileManager.default.fileExists(atPath: archiveMarker(in: id).path)
        do { return Chat(id: id, messages: try FirstLocalChatHistory.read(from: id), archived: archived) }
        catch { return Chat(id: id, error: "Hearth couldn’t read this chat.", readable: false, archived: archived) }
    }

    nonisolated static func localReply(_ messages: [FirstLocalChatMessage]) async throws -> FirstLocalChatMessage {
        let model = UserDefaults.standard.string(forKey: FirstLaunch.modelKey)
            ?? EnvConfigStore.configuredModel(at: .shared, environment: ProcessInfo.processInfo.environment)
            ?? MacPreflightService.recommendedModel()
        return try await OllamaService.localReply(model: model, messages: messages)
    }
}
