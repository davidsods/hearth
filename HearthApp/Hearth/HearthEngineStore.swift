import Foundation
import SQLite3

enum HearthEngineKind: String, Equatable, CaseIterable {
    case legacy
    case nb
}

/// Product cutover gate — no UI; David enables when nb may use the production bot token.
enum HearthNbCutoverStore {
    static let userDefaultsKey = "hearthNbCutoverEnabled"

    static func isEnabled(defaults: UserDefaults = .standard) -> Bool {
        defaults.bool(forKey: userDefaultsKey)
    }
}

/// User preference for which daemon engine Hearth.app supervises (default: legacy).
enum HearthEngineStore {
    static let userDefaultsKey = "hearthEngine"

    static func readKind(defaults: UserDefaults = .standard) -> HearthEngineKind {
        guard let raw = defaults.string(forKey: userDefaultsKey),
              let kind = HearthEngineKind(rawValue: raw) else {
            return .legacy
        }
        return kind
    }

    /// Engine used for LaunchAgent wiring; locked to legacy until cutover is enabled.
    static func effectiveKind(defaults: UserDefaults = .standard) -> HearthEngineKind {
        guard HearthNbCutoverStore.isEnabled(defaults: defaults) else { return .legacy }
        return readKind(defaults: defaults)
    }

    static func writeKind(_ kind: HearthEngineKind, defaults: UserDefaults = .standard) {
        defaults.set(kind.rawValue, forKey: userDefaultsKey)
    }

    static func engineToggleAvailable(defaults: UserDefaults = .standard) -> Bool {
        HearthNbCutoverStore.isEnabled(defaults: defaults)
    }
}

struct HearthEngineConfig: Equatable {
    static let legacyLaunchAgentLabel = "com.hearth.daemon"
    static let nbLaunchAgentLabel = "com.hearth.nb"

    let kind: HearthEngineKind

    var launchAgentLabel: String {
        switch kind {
        case .legacy: return Self.legacyLaunchAgentLabel
        case .nb: return Self.nbLaunchAgentLabel
        }
    }

    var peerLaunchAgentLabel: String {
        switch kind {
        case .legacy: return Self.nbLaunchAgentLabel
        case .nb: return Self.legacyLaunchAgentLabel
        }
    }

    var daemonLaunchWrapperFileName: String {
        switch kind {
        case .legacy: return "hearth-daemon-launch"
        case .nb: return "hearth-nb-launch"
        }
    }

    var stderrLogFileName: String {
        switch kind {
        case .legacy: return "hearth-daemon.stderr.log"
        case .nb: return "hearth-nb.stderr.log"
        }
    }

    var stdoutLogFileName: String {
        switch kind {
        case .legacy: return "hearth-daemon.stdout.log"
        case .nb: return "hearth-nb.stdout.log"
        }
    }

    func launchAgentPlist(home: URL = FileManager.default.homeDirectoryForCurrentUser) -> URL {
        home.appendingPathComponent("Library/LaunchAgents/\(launchAgentLabel).plist")
    }

    func daemonLaunchWrapper(appSupport: URL) -> URL {
        appSupport.appendingPathComponent("bin/\(daemonLaunchWrapperFileName)", isDirectory: false)
    }

    func venvPython(appSupport: URL) -> URL {
        switch kind {
        case .legacy:
            return appSupport.appendingPathComponent("venv/bin/python")
        case .nb:
            return appSupport.appendingPathComponent("venv-nb/bin/python")
        }
    }

    var statusPythonArguments: [String] {
        switch kind {
        case .legacy:
            return ["-m", "hearth_daemon", "--status"]
        case .nb:
            return ["-m", "hearth_nb", "status"]
        }
    }

    static func current(defaults: UserDefaults = .standard) -> HearthEngineConfig {
        HearthEngineConfig(kind: HearthEngineStore.effectiveKind(defaults: defaults))
    }
}

struct HearthActivityEntry: Identifiable, Sendable {
    let id: String
    let timestamp: Date
    let sentence: String
    let approval: String
}

enum HearthActivityJournal {
    enum ReadError: Error { case unavailable, currentEngineRequired }

    static func read(in support: URL) throws -> [HearthActivityEntry] {
        let url = HearthPaths(support: support).nbDataDirectory.appendingPathComponent("hearth.db")
        var database: OpaquePointer?
        defer { sqlite3_close(database) }
        guard sqlite3_open_v2(url.path, &database, SQLITE_OPEN_READONLY, nil) == SQLITE_OK else {
            if HearthEngineStore.effectiveKind() == .legacy {
                do {
                    _ = try FileManager.default.attributesOfItem(atPath: url.path)
                } catch let error as CocoaError where
                    error.code == .fileNoSuchFile || error.code == .fileReadNoSuchFile {
                    throw ReadError.currentEngineRequired
                } catch {
                    throw ReadError.unavailable
                }
            }
            throw ReadError.unavailable
        }

        var statement: OpaquePointer?
        defer { sqlite3_finalize(statement) }
        // Undo snapshots hold destinations for some legacy actions.
        let query = """
            SELECT id, created_at, action_type, forward_json,
                   CASE WHEN action_type IN ('calendar_create', 'calendar_update', 'apple_notes_write', 'file_organize')
                        THEN inverse_json END
            FROM action_journal
            ORDER BY created_at DESC, rowid DESC
            """
        guard sqlite3_prepare_v2(database, query, -1, &statement, nil) == SQLITE_OK else {
            throw ReadError.unavailable
        }

        func column(_ index: Int32) -> String? {
            sqlite3_column_text(statement, index).map { String(cString: $0) }
        }

        let clock = ISO8601DateFormatter()
        var entries: [HearthActivityEntry] = []
        while true {
            switch sqlite3_step(statement) {
            case SQLITE_DONE:
                return entries
            case SQLITE_ROW:
                guard let id = column(0), let created = column(1), let timestamp = clock.date(from: created),
                      let action = column(2), let forward = fields(column(3)) else {
                    throw ReadError.unavailable
                }
                let inverse = fields(column(4))
                let after = inverse?["after"] as? [String: Any]
                let destinations = (inverse?["steps"] as? [[String: Any]] ?? []).compactMap { step -> String? in
                    if step["op"] as? String == "restore" { return "the Trash" }
                    guard let root = step["root_path"] as? String,
                          let parts = step["src_parts"] as? [String], !parts.isEmpty else { return nil }
                    return ([root] + parts).joined(separator: "/")
                }
                let organized = destinations.isEmpty ? nil : destinations.formatted()
                let destination = [forward["destination"], forward["list_label"], forward["list_name"],
                                   after?["calendar"], inverse?["folder"], organized]
                    .compactMap { ($0 as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) }
                    .first { !$0.isEmpty }
                let approval: String
                switch forward["approval"] as? String {
                case "allow_once": approval = "Allow once"
                case "always_for_this_site": approval = "Always for this site"
                default: approval = "Approval not recorded"
                }
                entries.append(.init(id: id, timestamp: timestamp,
                                     sentence: sentence(for: action, forward: forward, destination: destination),
                                     approval: approval))
            default:
                throw ReadError.unavailable
            }
        }
    }

    private static func fields(_ json: String?) -> [String: Any]? {
        guard let json else { return nil }
        return (try? JSONSerialization.jsonObject(with: Data(json.utf8))) as? [String: Any]
    }

    private static func sentence(for action: String, forward: [String: Any], destination: String?) -> String {
        let phrase: String
        let preposition: String
        switch action {
        case "send_outbound_message": (phrase, preposition) = ("sent a message", "to")
        case "calendar_create": (phrase, preposition) = ("added a calendar event", "to")
        case "calendar_update": (phrase, preposition) = ("updated a calendar event", "in")
        case "file_organize": (phrase, preposition) = ("organized files", "at")
        case "preference_save": (phrase, preposition) = ("saved a preference", "in")
        case "preference_forget": (phrase, preposition) = ("forgot a preference", "in")
        case "list_add": (phrase, preposition) = ("added items", "to")
        case "list_remove": (phrase, preposition) = ("removed items", "from")
        case "list_clear": (phrase, preposition) = ("cleared a list", "in")
        case "reminder_create": (phrase, preposition) = ("set a reminder", "in")
        case "reminder_cancel": (phrase, preposition) = ("cancelled a reminder", "in")
        case "note_save": (phrase, preposition) = ("saved a note", "in")
        case "note_edit": (phrase, preposition) = ("edited a note", "in")
        case "note_delete": (phrase, preposition) = ("deleted a note", "from")
        case "apple_notes_write":
            phrase = (forward["operation"] as? String) == "append" ? "added to an Apple note" : "wrote an Apple note"
            preposition = "in"
        default: (phrase, preposition) = ("recorded an action", "in")
        }
        if action == "list_clear", let destination { return "Hearth cleared the \(destination) list." }
        return "Hearth \(phrase)\(destination.map { " \(preposition) \($0)" } ?? "")."
    }
}
