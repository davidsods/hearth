import AppKit
import SwiftUI

private struct Fixture: Decodable {
    let messages: [String]
    let replyPrefix: String
    let history: [FirstLocalChatMessage]
}

@main struct WorkspaceChecks {
    @MainActor static func main() {
        if CommandLine.arguments.dropFirst().first == "ui" { WorkspaceTestHost.main() }
        Task {
            do { try await runChecks(); exit(0) }
            catch { fputs("\(error)\n", stderr); exit(1) }
        }
        dispatchMain()
    }

    @MainActor private static func runChecks() async throws {
        let arguments = Array(CommandLine.arguments.dropFirst())
        if arguments[0] == "index-clear" {
            try await checkIndexClear(URL(fileURLWithPath: arguments[1]), sandboxAvailable: arguments[2] == "0")
            return
        }
        if arguments[0] == "first-launch" {
            await checkFirstLaunch(workspaceEnabled: arguments[1] == "on")
            return
        }
        let config = URL(fileURLWithPath: arguments[1])
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: config))
        let store = makeStore(fixture, arguments: arguments)
        switch arguments[0] {
        case "seed":
            await seed(store, fixture: fixture)
            checkPalette()
        case "reopen":
            reopen(store, fixture: fixture)
        case "unreadable":
            store.load()
            precondition(store.chats.count == 1)
            let chat = store.chats[0]
            store.setDraft("Synthetic draft", in: chat.id)
            precondition(!chat.readable && chat.error != nil && !store.chats[0].canSend)
        default:
            fatalError("Unknown check")
        }
    }

    @MainActor private static func checkIndexClear(_ support: URL, sandboxAvailable: Bool) async throws {
        let defaults = UserDefaults(suiteName: "hearth-index-clear-check-\(UUID())")!
        defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true, HearthEngineStore.userDefaultsKey: "nb"])
        DaemonManager.preferences = defaults
        let launchctl = FakeLaunchctlRunner()
        launchctl.responses["gui/\(getuid())/com.hearth.nb"] = "pid = 42"
        DaemonManager.launchctlRunner = launchctl
        let paths = HearthPaths(support: support)
        let manager = DaemonManager(paths: paths)
        let marker = paths.dataDirectory.appendingPathComponent("connection-scopes-runtime.json")
        let database = support.appendingPathComponent("verified.db").path
        let invoked = support.appendingPathComponent("index-clear-invoked")

        for state in [[], ["41", database], ["42", database + ".other"], ["42", database]] {
            let verified = state == ["42", database]
            try JSONEncoder().encode(state).write(to: marker)
            do {
                let result = try await manager.clearLocalIndex(confirmedDatabase: database)
                precondition(verified && sandboxAvailable && result == "Local index cleared.")
            } catch DaemonManagerError.bootstrapFailed(let detail) {
                let expectedError = verified ? "sandbox_apply" : "The connection scopes runtime changed."
                precondition(!(verified && sandboxAvailable) && detail.contains(expectedError))
            }
            precondition(FileManager.default.fileExists(atPath: invoked.path) == (verified && sandboxAvailable))
        }
    }

    @MainActor private static func checkFirstLaunch(workspaceEnabled: Bool) async {
        let defaults = UserDefaults.standard
        defer { defaults.removePersistentDomain(forName: Bundle.main.bundleIdentifier!) }
        defaults.register(defaults: [FirstLaunch.flag: true, MacWorkspace.flag: workspaceEnabled])
        precondition(FirstLaunch.isActive() && MacWorkspace.enabled == workspaceEnabled)

        let state = AppState()
        let flow = FirstLaunchFlow()
        precondition(flow.stage == .welcome && state.showOnboarding && !state.canOpenWorkspace)
        state.finishFirstLaunch(flow)
        precondition(state.showOnboarding && !defaults.bool(forKey: OnboardingStore.completedKey))

        await flow.prepare { _ in .ready("synthetic:model") }
        flow.showConnections()
        state.finishFirstLaunch(flow)

        precondition(flow.stage == .chat && defaults.string(forKey: FirstLaunch.modelKey) == "synthetic:model")
        precondition(state.showOnboarding != workspaceEnabled)
        precondition(state.canOpenWorkspace == workspaceEnabled)
        precondition(defaults.bool(forKey: OnboardingStore.completedKey) == workspaceEnabled)
        precondition(FirstLaunch.isActive() != workspaceEnabled)

        // Returning user from the first-launch preview: saved model, onboarding still incomplete.
        defaults.removePersistentDomain(forName: Bundle.main.bundleIdentifier!)
        defaults.register(defaults: [FirstLaunch.flag: true, MacWorkspace.flag: workspaceEnabled])
        defaults.set("synthetic:model", forKey: FirstLaunch.modelKey)
        precondition(FirstLaunch.isActive())
        let returningState = AppState()
        let returningFlow = FirstLaunchFlow()
        precondition(returningFlow.stage == .chat)
        precondition(returningState.showOnboarding && !returningState.canOpenWorkspace)
        returningState.finishFirstLaunch(returningFlow)
        precondition(returningFlow.stage == .chat)
        precondition(returningState.showOnboarding != workspaceEnabled)
        precondition(returningState.canOpenWorkspace == workspaceEnabled)
        precondition(defaults.bool(forKey: OnboardingStore.completedKey) == workspaceEnabled)
        precondition(FirstLaunch.isActive() != workspaceEnabled)
    }

    @MainActor private static func seed(_ store: WorkspaceChats, fixture: Fixture) async {
        store.load()
        precondition(store.chats.count == (fixture.history.isEmpty ? 0 : 1))
        let ids = fixture.messages.map { message in
            let id = store.create()!
            store.setDraft(message, in: id)
            return id
        }
        // Each pending reply must land in its original chat.
        await withTaskGroup(of: Void.self) { group in
            for id in ids { group.addTask { await store.send(in: id) } }
        }
        reopen(store, fixture: fixture)
    }

    @MainActor private static func reopen(_ store: WorkspaceChats, fixture: Fixture) {
        store.load()
        let hasLegacy = !fixture.history.isEmpty
        precondition(store.chats.count == fixture.messages.count + (hasLegacy ? 1 : 0))
        precondition(Set(store.chats.map(\.id)).count == store.chats.count)
        if hasLegacy {
            let legacy = store.chats[0]
            precondition(legacy.messages.map(\.content) == fixture.history.map(\.content))
            precondition(legacy.messages.map(\.role) == fixture.history.map(\.role))
        }
        for message in fixture.messages {
            let chat = store.chats.first { $0.title == message }!
            precondition(chat.messages.map(\.content) == [message, fixture.replyPrefix + message])
            precondition(chat.messages.map(\.role) == ["user", "assistant"])
            precondition(chat.draft.isEmpty && chat.error == nil)
        }
    }

    @MainActor private static func checkPalette() {
        for (color, rgb) in [
            (WorkspacePalette.salt, 0xF1F1F0), (WorkspacePalette.slate, 0xDADBE2),
            (WorkspacePalette.ink, 0x222438), (WorkspacePalette.cobalt, 0x384BDF)
        ] {
            let swatch = NSColor(color).usingColorSpace(.sRGB)!
            let bytes = [swatch.redComponent, swatch.greenComponent, swatch.blueComponent].map {
                Int(($0 * 255).rounded())
            }
            precondition(bytes == [rgb >> 16, (rgb >> 8) & 255, rgb & 255])
        }
    }
}

@MainActor private func makeStore(_ fixture: Fixture, arguments: [String]) -> WorkspaceChats {
    WorkspaceChats(
        support: URL(fileURLWithPath: arguments[2], isDirectory: true),
        reply: { transcript in
            let content = transcript.last!.content
            precondition(fixture.messages.contains(content) && transcript.count == 1)
            return .init(role: "assistant", content: fixture.replyPrefix + content)
        },
        guardRoot: URL(fileURLWithPath: arguments[3], isDirectory: true),
        python: URL(fileURLWithPath: arguments[4])
    )
}

// The bundle entry point uses the actual workspace view with isolated app support and reply.
struct WorkspaceTestHost: App {
    @State private var store: WorkspaceChats

    init() {
        let arguments = Array(CommandLine.arguments.dropFirst())
        let data = try! Data(contentsOf: URL(fileURLWithPath: arguments[1]))
        let fixture = try! JSONDecoder().decode(Fixture.self, from: data)
        _store = State(initialValue: makeStore(fixture, arguments: arguments))
    }

    var body: some Scene {
        Window("Workspace Fixture", id: "fixture") {
            MacWorkspace(store: store) { _, request in
                precondition(!request)
                return .pending
            }
        }
        .defaultSize(width: 920, height: 640)
    }
}
