import Foundation

@main struct ConnectionScopeChecks {
    struct Fixture: Decodable {
        struct Account: Decodable { let id: String; let label: String }
        let accounts: [Account]
        let mailbox_paths: [[String]]
        let calendars: [ConnectionScopes.Calendar]
        let folder_names: [String]
    }

    static func main() async throws {
        let args = CommandLine.arguments
        let support = URL(fileURLWithPath: args[2])
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: URL(fileURLWithPath: args[3])))
        let firstMailbox = ConnectionScopes.Mailbox(account: fixture.accounts[0].id,
            label: fixture.accounts[0].label, path: fixture.mailbox_paths[0])
        let secondMailbox = ConnectionScopes.Mailbox(account: fixture.accounts[1].id,
            label: fixture.accounts[1].label, path: fixture.mailbox_paths[1])
        let folders = fixture.folder_names.map { ConnectionScopes.Folder(support.appendingPathComponent($0))! }
        switch args[1] {
        case "select":
            precondition(ConnectionScopes.load(in: support).folders.isEmpty)
            try ConnectionScopes(calendar: fixture.calendars[0], email: firstMailbox,
                                 folders: folders, notifications: true).save(in: support)
        case "change":
            var scopes = ConnectionScopes.load(in: support)
            precondition(scopes.email == firstMailbox && scopes.folders == folders)
            precondition(scopes.email?.displayPath == "Projects › Inbox")
            precondition(scopes.calendar == fixture.calendars[0] && scopes.notifications)
            scopes.email = secondMailbox
            scopes.folders = [folders[1]]
            try scopes.save(in: support)
        case "recheck":
            let scopes = ConnectionScopes.load(in: support)
            precondition(scopes.email == secondMailbox && scopes.folders == [folders[1]])
            let moved = support.appendingPathComponent("moved")
            try FileManager.default.moveItem(atPath: folders[1].path, toPath: moved.path)
            precondition(!scopes.folders[0].available)
            precondition(ConnectionScopes.message(selected: true, present: true, permission: .denied) == "Access denied")
            precondition(ConnectionScopes.message(selected: true, present: false, permission: .connected) == "Selection unavailable")
            try await checkRuntimeGate(support)
        default: preconditionFailure("Unknown operation")
        }
    }

    private static func checkRuntimeGate(_ support: URL) async throws {
        let defaults = UserDefaults(suiteName: "hearth-scope-check-\(UUID())")!
        defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true, HearthEngineStore.userDefaultsKey: "nb"])
        DaemonManager.preferences = defaults
        let launchctl = FakeLaunchctlRunner()
        launchctl.responses["gui/\(getuid())/com.hearth.nb"] = "pid = 42"
        DaemonManager.launchctlRunner = launchctl
        let paths = HearthPaths(support: support)
        let manager = DaemonManager(paths: paths)
        let runtime = paths.dataDirectory.appendingPathComponent("connection-scopes-runtime.json")
        let db = support.appendingPathComponent("custom.sqlite").path
        for (state, expected) in [([], nil), (["41", db], nil), (["42", db], db)] as [([String], String?)] {
            try JSONEncoder().encode(state).write(to: runtime)
            let active = await manager.connectionScopeDatabase()
            precondition(active == expected)
        }
    }
}
