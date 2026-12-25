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
    struct Update: Decodable { let id, chat, text: String; let run: String? }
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
        var notify: @MainActor (URL, Update) async -> MacDelivery.Outcome = { support, update in
            await ConnectionScopes.notify(in: support, chat: update.chat, update: update.id)
        }
    }

    /// Runs the helper off the main thread and returns its last line. Its error output is dropped, never shown or logged.
    nonisolated static func output(executable: URL, arguments: [String], environment: [String: String],
                                   directory: URL, input: Data) async throws -> Data {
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
        return Data(line)
    }
}

/// What the app did with each update, for the Debug panel: fixed words and run ids, never the text.
struct MacDelivery: Codable, Equatable {
    enum Step: String, Codable { case chat, notification }
    enum Outcome: String, Codable {
        case saved, posted, failed, off
        case notAllowed = "not_allowed", appActive = "app_active", serviceStopped = "service_stopped"
    }
    enum Reason: String, Codable { case chatUnreadable = "chat_unreadable", writeFailed = "write_failed", macosRefused = "macos_refused" }
    let run: String
    let step: Step
    var outcome: Outcome
    var attempts = 1
    var reason: Reason?
    var at: Double

    static func file(in support: URL) -> URL { support.appendingPathComponent("data/mac-delivery.json") }

    static func load(in support: URL) -> [Self] {
        (try? JSONDecoder().decode([Self].self, from: Data(contentsOf: file(in: support)))) ?? []
    }

    static func record(_ step: Step, _ outcome: Outcome, reason: Reason? = nil, run: String?, in support: URL, now: Date = .now) {
        guard let run else { return }
        var rows = load(in: support), row = Self(run: run, step: step, outcome: outcome, reason: reason, at: now.timeIntervalSince1970)
        if let index = rows.firstIndex(where: { $0.run == run && $0.step == step }) {
            // The app doesn't read an unreadable chat again, so that isn't another attempt.
            if reason == .chatUnreadable, rows[index].reason == reason { return }
            row.attempts = rows.remove(at: index).attempts + 1
        }
        try? JSONEncoder().encode(Array((rows + [row]).suffix(200))).write(to: file(in: support), options: .atomic)
    }
}
