import Foundation
import Observation

@MainActor @Observable
final class WorkspaceChats {
    struct Chat: Identifiable {
        let id: URL
        var messages: [FirstLocalChatMessage] = []
        var draft = ""
        var sending = false
        var error: String?
        var readable = true

        var title: String {
            if let content = messages.first(where: { $0.role == "user" })?.content {
                return String(content.split(whereSeparator: \.isWhitespace).joined(separator: " ").prefix(48))
            }
            return "Untitled Chat"
        }

        var canSend: Bool { readable && !sending && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    }

    typealias Reply = ([FirstLocalChatMessage]) async throws -> FirstLocalChatMessage
    let support: URL
    private let reply: Reply
    private let guardRoot: URL?
    private let python: URL
    private var loaded = false
    private(set) var chats: [Chat] = []
    private(set) var error: String?
    private var directory: URL { support.appendingPathComponent("workspace-chats", isDirectory: true) }

    init(
        support: URL = HearthPaths.shared.appSupportDirectory,
        reply: @escaping Reply = WorkspaceChats.localReply,
        guardRoot: URL? = OllamaService.chatGuardRoot,
        python: URL = OllamaService.chatGuardPython
    ) {
        self.support = support
        self.reply = reply
        self.guardRoot = guardRoot
        self.python = python
    }

    func load() {
        guard !loaded else { return }
        loaded = true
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

    func send(in id: URL) async {
        guard let index = chats.firstIndex(where: { $0.id == id }), chats[index].canSend else { return }
        let content = chats[index].draft.trimmingCharacters(in: .whitespacesAndNewlines)
        chats[index].sending = true
        chats[index].error = nil
        defer { chats[index].sending = false }
        do {
            let result = try await reply(chats[index].messages + [.init(role: "user", content: content)])
            chats[index].messages = try await FirstLocalChatHistory.save(
                user: content, reply: result, to: id, root: guardRoot, python: python)
            chats[index].draft = ""
            await ConnectionScopes.notify(in: support)
        } catch {
            chats[index].error = (error as? OllamaService.UnverifiedRuntime)?.errorDescription
                ?? "Hearth couldn’t finish this turn. Try again."
        }
    }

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
