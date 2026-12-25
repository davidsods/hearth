import Foundation
import UserNotifications

/// What the background service and `mac-check` last wrote to `data/mac-checks.json`.
struct MacChecks: Decodable {
    struct Check: Decodable, Equatable {
        enum State: String, Decodable { case proposed, on, paused }
        let chat: String
        let state: State
        let summary, note, next: String
        let canResume: Bool
        enum CodingKeys: String, CodingKey { case chat, state, summary, note, next, canResume = "can_resume" }
    }
    struct Update: Decodable { let id, chat, text: String }
    enum Action: String {
        case approve, decline, pause, resume
        /// Shown in the chat as the user's own message, so the thread records what they chose.
        var message: String {
            switch self {
            case .approve: "Turn it on"
            case .decline: "Leave it off"
            case .pause: "Pause this check"
            case .resume: "Resume this check"
            }
        }
    }
    static let stopped = "Hearth’s background service isn’t running, so this check can’t run. It continues when Hearth starts again."
    var checks: [Check] = []
    var updates: [Update] = []

    static func load(in support: URL) -> Self? {
        let file = support.appendingPathComponent("data/mac-checks.json")
        return (try? Data(contentsOf: file)).flatMap { try? JSONDecoder().decode(Self.self, from: $0) }
    }

    /// The outside world, replaced in tests.
    struct Runtime {
        var enabled: @MainActor () -> Bool = { DaemonManager.shared.macChecksEnabled }
        var running: @MainActor () async -> Bool = { await DaemonManager.shared.connectionScopeDatabase() != nil }
        var run: @MainActor ([String: String]) async throws -> String = { try await DaemonManager.shared.macCheck($0) }
        var notify: @MainActor (URL, Update) async -> Void = { support, update in
            await ConnectionScopes.notify(in: support, chat: update.chat, update: update.id)
        }
    }

    /// Runs the helper off the main thread. Its error output is dropped, never shown or logged.
    nonisolated static func reply(executable: URL, arguments: [String], environment: [String: String],
                                  directory: URL, input: Data) async throws -> String {
        struct Reply: Decodable { let reply: String }
        let process = Process(), stdin = Pipe(), stdout = Pipe()
        process.executableURL = executable
        process.arguments = arguments
        process.environment = environment
        process.currentDirectoryURL = directory
        process.standardInput = stdin
        process.standardOutput = stdout
        process.standardError = FileHandle.nullDevice
        try process.run()
        try stdin.fileHandleForWriting.write(contentsOf: input)
        try stdin.fileHandleForWriting.close()
        let output = stdout.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0, let line = output.split(separator: UInt8(ascii: "\n")).last else {
            throw URLError(.cannotDecodeContentData)
        }
        return try JSONDecoder().decode(Reply.self, from: Data(line)).reply
    }
}
