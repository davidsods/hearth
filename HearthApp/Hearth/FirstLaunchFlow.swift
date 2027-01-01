import AppKit
import Contacts
import CoreServices
import EventKit
import SwiftUI
import UserNotifications
enum FirstLaunch {
    static let flag = "hearth.firstLaunch.enabled", modelKey = "hearth.firstLaunch.model"
    static let suggestion = "Give me a heads-up the night before if my first meeting starts before 9 AM."
    static func isActive(in defaults: UserDefaults = .standard) -> Bool {
        defaults.bool(forKey: flag) && !defaults.bool(forKey: OnboardingStore.completedKey)
    }
}
enum FirstLaunchConnection: String, CaseIterable, Identifiable {
    case calendar, email, files, notifications
    var id: Self { self }
    var title: String { rawValue.capitalized }
    var settingsURL: URL {
        let pane = self == .notifications ? "com.apple.Notifications-Settings.extension" : "com.apple.preference.security"
        return URL(string: "x-apple.systempreferences:" + pane)!
    }
}
enum PersonalConnection: Hashable {
    case contacts, appleNotes

    var title: String {
        switch self {
        case .contacts: return "Contacts"
        case .appleNotes: return "Apple Notes"
        }
    }
}

enum FirstLaunchOutcome: String {
    case pending = "Not connected", connected = "Connected", denied = "Access denied"
    case skipped = "Skipped", failed = "Couldn’t connect"
}
@MainActor @Observable
final class FirstLaunchFlow {
    enum Stage { case welcome, connections, chat }
    enum Runtime: Equatable {
        case cloudEnabled, recoveryBlocked(String)
        case preparing(String = "Preparing the local model…"), failed(String, installOllama: Bool = false), ready(String)
    }
    typealias Progress = @MainActor @Sendable (String) -> Void
    private(set) var stage = Stage.welcome
    private(set) var runtime = Runtime.preparing()
    private(set) var outcomes: [FirstLaunchConnection: FirstLaunchOutcome] = [:]
    private var queue: [FirstLaunchConnection] = []
    private(set) var working = false
    private let defaults: UserDefaults
    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        guard let model = defaults.string(forKey: FirstLaunch.modelKey) else { return }
        runtime = .ready(model)
        stage = .chat
    }
    var current: FirstLaunchConnection? { queue.first }
    func outcome(_ connection: FirstLaunchConnection) -> FirstLaunchOutcome { outcomes[connection] ?? .pending }
    func prepare(
        request: OllamaService.LocalRequest = OllamaService.localRequest,
        preflight: (String) -> BundledPreflightReport = { MacPreflightService.evaluate(model: $0) },
        using prepareRuntime: (@MainActor (@escaping Progress) async -> Runtime)? = nil
    ) async {
        guard stage == .welcome, !working else { return }
        let recoveryOnly: Bool
        switch runtime {
        case .cloudEnabled, .recoveryBlocked: recoveryOnly = true
        default: recoveryOnly = false
        }
        working = true
        runtime = .preparing()
        var acceptingProgress = true
        let onProgress: Progress = { [weak self] line in
            guard acceptingProgress, let percent = line.range(of: #"\b[0-9]{1,3}%"#, options: .regularExpression) else { return }
            self?.runtime = .preparing("Downloading the local model… \(line[percent])")
        }
        if let prepareRuntime {
            runtime = await prepareRuntime(onProgress)
        } else {
            runtime = await FirstLaunchMac.prepare(recoveryOnly: recoveryOnly, request: request,
                                                   preflight: preflight, onProgress: onProgress)
        }
        acceptingProgress = false
        working = false
    }
    func showConnections() { if stage == .welcome, case .ready = runtime { stage = .connections } }
    // Setup can record a choice, but only managed Connections can verify access.
    private(set) var folderNeedsConfirmation = false
    func statusLabel(_ connection: FirstLaunchConnection) -> String {
        if connection == .files && folderNeedsConfirmation { return "Pending confirmation" }
        return outcome(connection).rawValue
    }
    func begin(_ connections: [FirstLaunchConnection]) {
        guard !working, queue.isEmpty else { return }
        queue = connections.filter { outcome($0) != .connected && !($0 == .files && folderNeedsConfirmation) }
    }
    typealias Permission = @MainActor (FirstLaunchConnection, Bool) async -> FirstLaunchOutcome
    func checkConnections(using permission: Permission = FirstLaunchMac.permission) async {
        guard !working, queue.isEmpty else { return }
        working = true
        for connection in FirstLaunchConnection.allCases {
            let reported = await permission(connection, false)
            let actual: FirstLaunchOutcome = connection == .files && reported == .connected ? .pending : reported
            if connection == .files && actual != .pending { folderNeedsConfirmation = false }
            if actual != .pending || [.connected, .denied].contains(outcome(connection)) { outcomes[connection] = actual }
        }
        working = false
    }
    func resolveCurrent(connect: Bool, using permission: Permission = FirstLaunchMac.permission) async {
        guard !working, let current else { return }
        working = true
        if connect {
            let result = await permission(current, true)
            if current == .files && (result == .pending || result == .connected) {
                folderNeedsConfirmation = true
                outcomes[current] = .pending
            } else {
                outcomes[current] = result
            }
        } else if outcome(current) == .pending { outcomes[current] = .skipped }
        queue.removeFirst()
        working = false
    }
    func finish(onReady: () -> Void = {}) {
        let returning = stage == .chat && defaults.string(forKey: FirstLaunch.modelKey) != nil
        guard stage == .connections || returning, !working, queue.isEmpty, case let .ready(model) = runtime else { return }
        defaults.set(model, forKey: FirstLaunch.modelKey)
        stage = .chat
        onReady()
    }
}
@MainActor enum FirstLaunchMac {
    static func prepare(
        recoveryOnly: Bool, request: OllamaService.LocalRequest,
        preflight: (String) -> BundledPreflightReport, onProgress: @escaping FirstLaunchFlow.Progress
    ) async -> FirstLaunchFlow.Runtime {
        let environment = ProcessInfo.processInfo.environment
        let model = EnvConfigStore.configuredModel(at: .shared, environment: environment) ?? MacPreflightService.recommendedModel()
        if recoveryOnly {
            return await checkReadiness(await OllamaService.cloudStatus(request), recoveryOnly: true) {
                if await OllamaService.isLocalModelAvailable(model, request: request) { return .ready(model) }
                return .recoveryBlocked("The configured model isn’t installed. Ask whoever manages Ollama to install it locally, then try again.")
            }
        }
        let report = preflight(model)
        guard report.supportsHearth else { return .failed("Hearth requires a Mac with Apple silicon.") }
        let app = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.electron.ollama")
        let cli = OllamaService.ollamaExecutable() ?? app?.appendingPathComponent("Contents/Resources/ollama").path
        if (try? await request("tags", nil)) == nil {
            guard let cli else { return .failed("Install Ollama, then try again.", installOllama: true) }
            let server = Process()
            server.executableURL = URL(fileURLWithPath: cli)
            server.arguments = ["serve"]
            server.environment = environment.merging(["OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_NO_CLOUD": "1"]) { _, local in local }
            server.standardOutput = FileHandle.nullDevice
            server.standardError = server.standardOutput
            try? server.run()
            for _ in 0..<20 {
                if await OllamaService.isReachable(timeout: 1) { break }
                try? await Task.sleep(for: .milliseconds(500))
            }
        }
        return await checkReadiness(await OllamaService.cloudStatus(request), recoveryOnly: false) {
            if await OllamaService.isLocalModelAvailable(model, request: request) { return .ready(model) }
            if report.shouldDeferDownload(modelReady: false, enabled: true) { return .failed("Free up space to download the model.") }
            let result = await OllamaService.pullModel(model, findExecutable: { cli }) { line in Task { @MainActor in onProgress(line) } }
            if case let .failed(message) = result { return .failed(message) }
            return await OllamaService.isLocalModelAvailable(model, request: request) ? .ready(model) : .failed("Local model unavailable. Try again.")
        }
    }

    private static func checkReadiness(
        _ status: OllamaService.CloudStatus,
        recoveryOnly: Bool,
        prepareModel: () async -> FirstLaunchFlow.Runtime
    ) async -> FirstLaunchFlow.Runtime {
        switch status {
        case .disabled: return await prepareModel()
        case .enabled: return .cloudEnabled
        case .unverified:
            // Only the recovery-only path stays read-only. A normal attempt keeps
            // the previous failure so Try Again can start Ollama or download the model.
            if recoveryOnly {
                return .recoveryBlocked("Hearth couldn’t verify that Ollama’s cloud features are off. Check that Ollama is running and up to date, then try again.")
            }
            return .failed(OllamaService.UnverifiedRuntime().localizedDescription)
        }
    }
    static func permission(_ connection: FirstLaunchConnection, request: Bool) async -> FirstLaunchOutcome {
        switch connection {
        case .calendar:
            let status = EKEventStore.authorizationStatus(for: .event)
            if status == .fullAccess { return .connected }
            if status == .denied || status == .restricted { return .denied }
            guard request else { return .pending }
            return (try? await EKEventStore().requestFullAccessToEvents()).map { $0 ? .connected : .denied } ?? .failed
        case .email: return await automationPermission("com.apple.mail", request: request)
        case .files:
            // The legacy status callback cannot verify managed folder identity.
            guard request else { return .pending }
            let key = "hearth.firstLaunch.folder"
            if let path = UserDefaults.standard.string(forKey: key),
               (try? FileManager.default.contentsOfDirectory(atPath: path)) != nil { return .pending }
            let panel = NSOpenPanel()
            panel.canChooseFiles = false
            panel.canChooseDirectories = true
            guard await panel.begin() == .OK, let folder = panel.url else { return .skipped }
            guard (try? FileManager.default.contentsOfDirectory(atPath: folder.path)) != nil else { return .failed }
            UserDefaults.standard.set(folder.path, forKey: key)
            return .pending
        case .notifications:
            let center = UNUserNotificationCenter.current()
            let status = await center.notificationSettings().authorizationStatus
            if status == .authorized || status == .provisional { return .connected }
            if status == .denied { return .denied }
            guard request else { return .pending }
            return (try? await center.requestAuthorization(options: [.alert, .sound])).map { $0 ? .connected : .denied } ?? .failed
        }
    }
    static func requestPersonalConnection(_ connection: PersonalConnection) async -> FirstLaunchOutcome {
        switch connection {
        case .contacts:
            switch CNContactStore.authorizationStatus(for: .contacts) {
            case .authorized: return .connected
            case .denied, .restricted: return .denied
            default: break
            }
            do {
                return try await CNContactStore().requestAccess(for: .contacts) ? .connected : .denied
            } catch {
                return CNContactStore.authorizationStatus(for: .contacts) == .denied ? .denied : .failed
            }
        case .appleNotes:
            return await automationPermission("com.apple.Notes", request: true)
        }
    }

    private static func automationPermission(_ bundleID: String, request: Bool) async -> FirstLaunchOutcome {
        if NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).isEmpty {
            guard request else { return .pending }
            guard let app = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID),
                  (try? await NSWorkspace.shared.openApplication(at: app, configuration: .init())) != nil else { return .failed }
        }
        return await Task.detached {
            let target = NSAppleEventDescriptor(bundleIdentifier: bundleID)
            switch AEDeterminePermissionToAutomateTarget(
                target.aeDesc, AEEventClass(kAECoreSuite), AEEventID(kAEGetData), request
            ) {
            case noErr: return .connected
            case OSStatus(errAEEventNotPermitted): return .denied
            case OSStatus(errAEEventWouldRequireUserConsent): return .pending
            default: return .failed
            }
        }.value
    }
}
struct FirstLaunchView: View {
    static let cloudExplanation = "Ollama’s cloud features are on. To keep chats on this Mac, turn them off and restart Ollama when it’s idle. If someone else manages Ollama, ask them to do this."
    static let cloudRecoveryGuide = "In the running Ollama service’s server.json (usually ~/.ollama/server.json for the account running Ollama), set disable_ollama_cloud to true. Keep the other settings unchanged. Restart Ollama only when it’s idle, then choose Try Again."

    @EnvironmentObject private var appState: AppState
    @State private var flow = FirstLaunchFlow()
    @State private var draft = ""
    @State private var messages = FirstLocalChatHistory.load()
    @State private var sending = false
    @State private var error: String?
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if let connection = flow.current {
                Text("Connect \(connection.title)?").font(.largeTitle)
                Button("Continue") { Task { await flow.resolveCurrent(connect: true) } }.buttonStyle(.borderedProminent)
                Button("Skip for now") { Task { await flow.resolveCurrent(connect: false) } }
            } else {
                switch flow.stage {
                case .welcome: welcome
                case .connections: connections.task { await flow.checkConnections() }
                case .chat: chat.task { await flow.checkConnections() }
                }
            }
        }
        .disabled(flow.working)
        .padding(28)
        .task {
            await flow.prepare()
            if flow.stage == .chat { appState.finishFirstLaunch(flow) }
        }
    }
    @ViewBuilder private var welcome: some View {
        Text("Your AI runs on this Mac").font(.largeTitle)
        switch flow.runtime {
        case let .preparing(message): ProgressView(message)
        case .cloudEnabled:
            Text(Self.cloudExplanation)
                .fixedSize(horizontal: false, vertical: true)
            DisclosureGroup("Details for whoever manages Ollama") {
                Text(Self.cloudRecoveryGuide)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
            Button("Try Again") { Task { await flow.prepare() } }
        case let .recoveryBlocked(message):
            Text(message).fixedSize(horizontal: false, vertical: true)
            Button("Try Again") { Task { await flow.prepare() } }
        case let .failed(message, install):
            Text(message).fixedSize(horizontal: false, vertical: true)
            if install { Link("Get Ollama for Mac", destination: URL(string: "https://ollama.com/download/mac")!) }
            Button("Try Again") { Task { await flow.prepare() } }
        case .ready:
            Button("Continue", action: flow.showConnections).buttonStyle(.borderedProminent)
        }
    }
    @ViewBuilder private var connections: some View {
        ForEach(FirstLaunchConnection.allCases) { connection in
            LabeledContent(connection.title, value: flow.statusLabel(connection))
            if connection == .files && flow.folderNeedsConfirmation {
                Text("After setup, confirm the folder in Workspace → Connections → Change Folders before searching it.")
                    .font(.callout)
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                connectionButton(connection)
            }
        }
        Button(flow.folderNeedsConfirmation || flow.outcomes.values.contains(.connected) ? "Open Chat" : "Skip for now") {
            appState.finishFirstLaunch(flow)
        }
        Button("Connect All") { flow.begin(FirstLaunchConnection.allCases) }
    }
    @ViewBuilder private func connectionButton(_ connection: FirstLaunchConnection) -> some View {
        switch flow.outcome(connection) {
        case .connected: EmptyView()
        case .denied:
            Link("Open \(connection.title) Settings", destination: connection.settingsURL)
            Button("Check Again") { Task { await flow.checkConnections() } }
        default: Button("Connect \(connection.title)") { flow.begin([connection]) }
        }
    }
    @ViewBuilder private var chat: some View {
        if messages.isEmpty { Button(FirstLaunch.suggestion) { draft = FirstLaunch.suggestion } }
        ScrollView {
            ForEach(Array(messages.enumerated()), id: \.offset) { _, message in
                LabeledContent(message.role == "user" ? "You" : "Hearth", value: message.content)
            }
        }
        if let error { Text(error).foregroundStyle(.red) }
        HStack {
            TextField("Message Hearth", text: $draft).onSubmit { Task { await send() } }
            Button(sending ? "Replying…" : "Send") { Task { await send() } }
        }.disabled(sending)
        if draft == FirstLaunch.suggestion { connectionButton(.calendar).disabled(sending) }
    }
    private func send() async {
        let content = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !sending, !content.isEmpty, case let .ready(model) = flow.runtime else { return }
        sending = true
        error = nil
        defer { sending = false }
        do {
            let turn = messages + [.init(role: "user", content: content)]
            let reply = try await OllamaService.localReply(model: model, messages: turn)
            messages = try await FirstLocalChatHistory.save(user: content, reply: reply)
            draft = ""
        } catch {
            self.error = (error as? OllamaService.UnverifiedRuntime)?.errorDescription ?? "Hearth couldn’t finish this turn. Try again."
        }
    }
}
