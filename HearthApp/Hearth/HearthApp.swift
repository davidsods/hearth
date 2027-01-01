import SwiftUI
#if HEARTH_SIDE_BY_SIDE_TEST
import CryptoKit
#endif

/// A test build can only start the isolated scene. A normal build rejects either test stamp.
@main
enum HearthLauncher {
    static func main() {
        let testID = Bundle.main.bundleIdentifier == "com.hearth.app.sidebyside-test"
        let testKey = Bundle.main.object(forInfoDictionaryKey: "HearthSideBySideTest")
        #if HEARTH_SIDE_BY_SIDE_TEST
        guard testID, testKey as? Bool == true else { exit(EXIT_FAILURE) }
        SideBySideTest.seedSyntheticMail()
        SideBySideTest.seedSampleTrip()
        SideBySideTest.seedPersonalSources()
        SideBySideTestApp.main()
        #else
        guard !testID, testKey == nil else { exit(EXIT_FAILURE) }
        HearthApp.main()
        #endif
    }
}

struct HearthApp: App {
    @NSApplicationDelegateAdaptor(HearthAppDelegate.self) private var appDelegate
    @ObservedObject private var appState = HearthServices.appState

    @State private var settingsNavigation = SettingsNavigation()

    init() {
        AutoUpdateController.checkForUpdatesIfNeeded()
    }

    var body: some Scene {
        Window("Welcome to Hearth", id: "onboarding") {
            if FirstLaunch.isActive() { FirstLaunchView().environmentObject(appState) }
            else { OnboardingView().environmentObject(appState) }
        }
        .defaultSize(width: 520, height: 560)
        .defaultLaunchBehavior(appState.showOnboarding ? .presented : .suppressed)

        Window("Hearth", id: "lifecycle") {
            InvisibleLifecycleHost()
                .environmentObject(appState)
        }
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 1, height: 1)
        .defaultLaunchBehavior(.presented)
        .commands { HearthMenuCommands() }

        Window("Hearth Workspace", id: MacWorkspace.windowID) {
            if MacWorkspace.enabled { MacWorkspace(store: HearthServices.chats, navigation: settingsNavigation) }
        }
        .defaultSize(width: 920, height: 640)
        .restorationBehavior(.disabled)
        .commandsRemoved()
        .defaultLaunchBehavior(appState.canOpenWorkspace ? .presented : .suppressed)

        Window("Hearth settings", id: "hearth-settings") {
            HearthSettingsView(navigation: settingsNavigation)
                .environmentObject(appState)
        }
        .defaultSize(width: 480, height: 380)
        .defaultLaunchBehavior(.suppressed)

        Window("Hearth Help", id: "hearth-help") {
            HearthHelp(workspace: appState.canOpenWorkspace, onboarding: appState.showOnboarding)
        }
        .defaultSize(width: 460, height: 340)
        .restorationBehavior(.disabled)
        .defaultLaunchBehavior(.suppressed)
    }
}

private struct HearthMenuCommands: Commands {
    @Environment(\.openWindow) private var openWindow

    var body: some Commands {
        CommandGroup(replacing: .appSettings) {
            Button("Settings…") { HearthAppNavigation.openHearthSettings() }
                .keyboardShortcut(",", modifiers: .command)
        }
        CommandGroup(replacing: .help) {
            Button("Hearth Help") { openWindow(id: "hearth-help") }
                .keyboardShortcut("?", modifiers: .command)
        }
    }
}

struct HearthHelp: View {
    let workspace: Bool
    let onboarding: Bool

    var guidance: [String] {
        if onboarding {
            return ["Finish setup in the welcome window. You can reopen the Setup wizard in Settings under Advanced.",
                    "If setup stalls, click the Hearth menu bar icon. Check the status and use the suggested fix if one appears."]
        }
        if workspace {
            return ["In Hearth Workspace, choose New Chat and ask a question. You can start without connecting an account.",
                    "To review access, press Command-comma and choose Open Connections.",
                    "If something stops working, check the Hearth menu bar icon for status and review permissions in Connections."]
        }
        return ["Use the Hearth menu bar icon to check status. To reopen the Setup wizard, choose Settings and then Advanced.",
                "If setup needs attention, follow the instructions in the wizard. Review Mac permissions in System Settings."]
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("Hearth Help").font(.title2.bold()).accessibilityAddTraits(.isHeader)
                ForEach(guidance, id: \.self) { Text($0).fixedSize(horizontal: false, vertical: true) }
                Button("Open Settings…") { HearthAppNavigation.openHearthSettings() }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(24)
        }
        .frame(minWidth: 340, minHeight: 220)
    }
}

#if HEARTH_SIDE_BY_SIDE_TEST
private enum SideBySideTest {
    static let launcherMarker = "hearth-side-by-side-isolated-launcher-v1"
    static let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        .appendingPathComponent("Hearth Test", isDirectory: true)
    /// Fail closed: sandboxed, inside this bundle's own container, and no symbolic link along the way.
    static var storageIsolated: Bool {
        guard ProcessInfo.processInfo.environment["APP_SANDBOX_CONTAINER_ID"] != nil,
              let bundleID = Bundle.main.bundleIdentifier else { return false }
        let container = "/Containers/\(bundleID)/"
        var url = support
        while url.path != "/" {
            if (try? FileManager.default.destinationOfSymbolicLink(atPath: url.path)) != nil { return false }
            url.deleteLastPathComponent()
        }
        return support.path.contains(container) && support.resolvingSymlinksInPath().path.contains(container)
    }
    static let model = Bundle.main.object(forInfoDictionaryKey: "HearthTestModel") as? String ?? "qwen4:35b-a3b"
    static let commit = Bundle.main.url(forResource: "source-revision", withExtension: "txt")
        .flatMap { try? String(contentsOf: $0, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines) }
        .flatMap { $0.isEmpty ? nil : $0 } ?? "Not stamped"

    static func rewriteEnvironment(
        bundle: Bundle = .main,
        storageIsolated: Bool = SideBySideTest.storageIsolated,
        parent: [String: String] = ProcessInfo.processInfo.environment
    ) -> [String: String]? {
        // Verify the same executable marker checked by the side-by-side installer.
        guard storageIsolated,
              bundle.bundleIdentifier == "com.hearth.app.sidebyside-test",
              bundle.object(forInfoDictionaryKey: "HearthSideBySideTest") as? Bool == true,
              let executable = bundle.executableURL,
              let bytes = try? Data(contentsOf: executable, options: .mappedIfSafe),
              bytes.range(of: Data(launcherMarker.utf8)) != nil else { return nil }
        // Allow only this feature into the child and preserve any explicit override.
        let rewrite = "HEARTH_NB_REWRITE_ENABLED"
        return [rewrite: parent[rewrite] ?? "1"]
    }

    static func rewritePrompt(
        for text: String, resources: URL?, environment: [String: String]? = rewriteEnvironment()
    ) async -> String? {
        guard let environment, let resources, let python = engineExecutable(in: resources),
              let input = try? JSONEncoder().encode(text) else { return nil }
        let runtime = python.deletingLastPathComponent().deletingLastPathComponent()
        // The signed engine ships its packages in the standalone Python tree.
        guard let output = try? await MacChecks.output(
            executable: python, arguments: ["-IBS", "-c", """
            import json, sys
            from pathlib import Path

            text = json.load(sys.stdin.buffer)
            version = f"python{sys.version_info.major}.{sys.version_info.minor}"
            sys.path.insert(0, str(Path(sys.argv[1]) / "lib" / version / "site-packages"))
            from hearth_nb.rewrite_turn import parse_rewrite_spec, rewrite_model_user_text, rewrite_turn_enabled

            spec = parse_rewrite_spec(text) if rewrite_turn_enabled() else None
            print(json.dumps(rewrite_model_user_text(spec) if spec is not None else None))
            """, runtime.path], environment: environment, directory: resources, input: input
        ) else { return nil }
        return try? JSONDecoder().decode(String?.self, from: output)
    }

    static func engineExecutable(in resources: URL) -> URL? {
        #if arch(arm64)
        let arch = "arm64"
        #else
        let arch = "x86_64"
        #endif
        let python = resources.appendingPathComponent("hearth-nb/python-\(arch)/bin/python3")
        guard python.resolvingSymlinksInPath().path.hasPrefix(resources.resolvingSymlinksInPath().path + "/"),
              FileManager.default.isExecutableFile(atPath: python.path) else {
            return nil
        }
        return python
    }

    private static let bundledMailbox = Bundle.main.url(forResource: "hea99-mailbox", withExtension: "json")
    private static let tripFilename = "hea360-trip-constraints.json"
    private static let documents = support.appendingPathComponent("synthetic-documents", isDirectory: true)
    private static let bundledTrip = Bundle.main.url(forResource: tripFilename, withExtension: nil)
    private static let tripQuestion = "What is the first hotel option in the sample trip document?"

    private static let personalFilename = "hea795-personal-sources.json"
    private static var bundledPersonalSources: URL? {
        Bundle.main.url(forResource: personalFilename, withExtension: nil)
    }
    private static let personalDirectory = support.appendingPathComponent("synthetic-personal-sources", isDirectory: true)

    enum PersonalSource: String, CaseIterable, Sendable {
        case calendar, contacts, notes, reminders

        var question: String {
            switch self {
            case .calendar: "What sample event is scheduled for tomorrow"
            case .contacts: "What's Jamie's sample phone number"
            case .notes: "What's in the sample packing note"
            case .reminders: "Which reminders are in the sample list"
            }
        }

        var unavailable: String {
            switch self {
            case .calendar: "Calendar is not connected"
            case .contacts: "Contacts are not connected"
            case .notes: "Apple Notes is not connected"
            case .reminders: "Reminders are not connected"
            }
        }

        static func matching(_ text: String) -> Self? {
            let prompt = text.replacingOccurrences(of: "’", with: "'")
            let question = prompt.hasSuffix("?") ? String(prompt.dropLast()) : prompt
            return allCases.first { question.caseInsensitiveCompare($0.question) == .orderedSame }
        }
    }

    private static func readPersonalFixture(at url: URL) -> Data? {
        let descriptor = open(url.path, O_RDONLY | O_NOFOLLOW_ANY | O_NONBLOCK)
        guard descriptor >= 0 else { return nil }
        let file = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        var info = stat()
        guard fstat(descriptor, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
              let data = try? file.read(upToCount: 4096) else { return nil }
        // Pin the synthetic resource even if a local bundle was modified after installation.
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        return digest == "cd9b1b1cfdc9b4b58fe9cccf9d58a56703bbd0e019a1941f684425fdf5f98a69" ? data : nil
    }

    static func seedPersonalSources() {
        guard storageIsolated, let bundled = bundledPersonalSources,
              let data = readPersonalFixture(at: bundled) else { return }
        do {
            try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
            // Keep the seed attempt even if the fixture is later removed.
            guard mkdir(personalDirectory.path, 0o700) == 0 else { return }
            let path = personalDirectory.appendingPathComponent(personalFilename).path
            let descriptor = open(path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW_ANY, 0o600)
            guard descriptor >= 0 else { return }
            let file = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
            try file.write(contentsOf: data)
        } catch {
            // The chat route reports unavailable sources if seeding fails.
        }
    }

    static func personalReply(for source: PersonalSource, enabled: Bool) -> String {
        guard enabled, storageIsolated, let bundled = bundledPersonalSources,
              readPersonalFixture(at: bundled) != nil,
              let data = readPersonalFixture(at: personalDirectory.appendingPathComponent(personalFilename)),
              let records = try? JSONDecoder().decode([String: String].self, from: data),
              let reply = records[source.rawValue] else { return source.unavailable }
        return reply
    }

    static func seedSampleTrip() {
        guard storageIsolated, let bundledTrip else { return }
        do {
            let data = try Data(contentsOf: bundledTrip)
            try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
            // Keep the seed attempt even if the document is later removed.
            guard mkdir(documents.path, 0o700) == 0 else { return }
            try data.write(to: documents.appendingPathComponent(tripFilename), options: .withoutOverwriting)
        } catch {
            // The chat route reports unavailable files if seeding fails.
        }
    }

    static func asksForSampleTrip(_ text: String) -> Bool {
        text.caseInsensitiveCompare(tripQuestion) == .orderedSame
    }

    static func firstSampleHotel(enabled: Bool) -> String {
        struct Trip: Decodable {
            struct Option: Decodable {
                struct Hotel: Decodable { let quote: String }
                let hotel: Hotel
            }
            let trip_options: [Option]
        }

        let unavailable = "Files are not connected"
        guard enabled, storageIsolated, let bundledTrip,
              let signedData = try? Data(contentsOf: bundledTrip) else { return unavailable }
        let path = documents.appendingPathComponent(tripFilename).path
        let descriptor = open(path, O_RDONLY | O_NOFOLLOW_ANY | O_NONBLOCK)
        guard descriptor >= 0 else { return unavailable }
        let file = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        var info = stat()
        guard fstat(descriptor, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
              let data = try? file.read(upToCount: signedData.count + 1), data == signedData,
              let quote = (try? JSONDecoder().decode(Trip.self, from: data))?.trip_options.first?.hotel.quote,
              !quote.isEmpty else { return unavailable }
        return quote
    }

    static func seedSyntheticMail() {
        guard storageIsolated, let bundledMailbox else { return }
        let directory = support.appendingPathComponent("synthetic-mail", isDirectory: true)
        do {
            try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
            // The directory records the seed attempt even if its mailbox is later removed.
            guard mkdir(directory.path, 0o700) == 0 else { return }
            try Data(contentsOf: bundledMailbox).write(
                to: directory.appendingPathComponent("mailbox.json"), options: .withoutOverwriting)
        } catch {
            // Chat remains usable and the reader reports unavailable mail.
        }
    }

    static func asksForRecentInbox(_ text: String) -> Bool {
        let prompt = text.lowercased().replacingOccurrences(of: "’", with: "'")
        let pattern = #"^(?:(?:can|could|would) you )?(?:please )?(?:what(?:'s| is) (?:new|recent) in (?:my |the )?inbox|(?:show|list|summarize|summarise|check) (?:me )?(?:my |the )?(?:inbox|(?:recent|latest) (?:inbox(?: (?:messages|mail))?|e-?mails?|mail)))[.!?]*$"#
        return prompt.range(of: pattern, options: .regularExpression) != nil
    }

    static func recentInbox(enabled: Bool) -> String {
        let unavailable = "Mail is not connected"
        guard enabled, storageIsolated, let bundledMailbox, let resources = Bundle.main.resourceURL else {
            return unavailable
        }
        #if arch(arm64)
        let architecture = "arm64"
        #else
        let architecture = "x86_64"
        #endif
        let python = resources.appendingPathComponent("hearth-nb/python-\(architecture)/bin/python3")
            .resolvingSymlinksInPath()
        guard python.path.hasPrefix(resources.resolvingSymlinksInPath().path + "/") else { return unavailable }
        let output = Pipe()
        let process = Process()
        process.executableURL = python
        process.currentDirectoryURL = support
        process.arguments = ["-I", "-B", "-m", "hearth_nb.mail.fixture", "recent-inbox", bundledMailbox.path]
        process.environment = [:]
        process.standardInput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        process.standardOutput = output
        do {
            try process.run()
            let data = output.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            guard process.terminationStatus == 0,
                  let reply = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !reply.isEmpty else { return unavailable }
            return reply
        } catch {
            return unavailable
        }
    }
}

private struct SideBySideTestApp: App {
    var body: some Scene {
        Window("Hearth Test", id: "side-by-side-test") {
            if SideBySideTest.storageIsolated { SideBySideTestChat() }
            else { Text("Sandbox storage is unavailable. Reinstall Hearth Test with the side-by-side installer.").padding(24) }
        }
            .defaultSize(width: 560, height: 520)
    }
}

/// Local chat and synthetic source replies share history inside the test container.
private struct SideBySideTestChat: View {
    @AppStorage("HearthTestSyntheticMail") private var syntheticSourcesEnabled = true
    @AppStorage("HearthTestSyntheticPersonalSources") private var personalSourcesEnabled = false
    @State private var messages = SideBySideTest.storageIsolated ? FirstLocalChatHistory.load(from: SideBySideTest.support) : []
    @State private var draft = ""
    @State private var status = ""
    @State private var busy = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            DisclosureGroup("Debug") {
                Text("Source revision: \(SideBySideTest.commit)")
                    .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                Text("Model: \(SideBySideTest.model)")
                Text("Isolation: \(SideBySideTest.launcherMarker)")
                Toggle("Use sample inbox and trip document", isOn: $syntheticSourcesEnabled)
                Toggle("Use sample Calendar, Contacts, Apple Notes, and Reminders", isOn: $personalSourcesEnabled)
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 8) {
                    ForEach(Array(messages.enumerated()), id: \.offset) { _, message in
                        Text("\(message.role == "user" ? "You" : "Hearth"): \(message.content)").textSelection(.enabled)
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            if !status.isEmpty { Text(status).foregroundStyle(.secondary) }
            HStack {
                TextField("Message (synthetic only)", text: $draft).onSubmit(send)
                Button("Send", action: send).disabled(busy || draft.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
        .padding(16)
        .frame(minWidth: 420, minHeight: 320)
    }

    private func send() {
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !busy, !text.isEmpty, SideBySideTest.storageIsolated else { return }
        busy = true
        draft = ""
        let inbox = SideBySideTest.asksForRecentInbox(text)
        let trip = SideBySideTest.asksForSampleTrip(text)
        let personalSource = SideBySideTest.PersonalSource.matching(text)
        let sourcesEnabled = syntheticSourcesEnabled
        let personalEnabled = sourcesEnabled && personalSourcesEnabled
        status = inbox ? "Checking the sample inbox…" :
            trip ? "Checking the sample trip document…" :
            personalSource != nil ? "Checking the sample source…" : "Waiting for the local model…"
        Task { @MainActor in
            defer { busy = false }
            do {
                if inbox || trip || personalSource != nil {
                    let reply = await Task.detached { () -> String in
                        if let personalSource {
                            return SideBySideTest.personalReply(for: personalSource, enabled: personalEnabled)
                        }
                        if trip { return SideBySideTest.firstSampleHotel(enabled: sourcesEnabled) }
                        return SideBySideTest.recentInbox(enabled: sourcesEnabled)
                    }.value
                    let history = messages + [.init(role: "user", content: text), .init(role: "assistant", content: reply)]
                    messages = history
                    if SideBySideTest.storageIsolated {
                        try FirstLocalChatHistory.write(history, to: SideBySideTest.support)
                    }
                } else {
                    let rewrite = await SideBySideTest.rewritePrompt(for: text, resources: Bundle.main.resourceURL)
                    let turn = FirstLocalChatMessage(role: "user", content: rewrite ?? text)
                    // Rewrites are stateless. Send only the current turn and its supplied source text.
                    let reply = try await OllamaService.localReply(
                        model: SideBySideTest.model, messages: rewrite == nil ? messages + [turn] : [turn])
                    messages = try await FirstLocalChatHistory.save(user: text, reply: reply, to: SideBySideTest.support)
                }
                status = ""
            } catch {
                status = "Local chat is unavailable: \(error.localizedDescription)"
            }
        }
    }
}
#endif
