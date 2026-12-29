import SwiftUI

/// Picks the app at launch. Only a bundle signed by `install-side-by-side-test-app.sh` takes the test route (HEA-687);
/// it never builds `HearthApp`, so its lifecycle, updater, daemon, LaunchAgent and connections are not reached.
@main
enum HearthLauncher {
    static func main() {
        if SideBySideTest.isActive { SideBySideTestApp.main() } else { HearthApp.main() }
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

/// Local-chat-only identity of the side-by-side test copy. The installer stamps the bundle id and Info.plist key; it writes the model into this bundle id's own preference domain.
enum SideBySideTest {
    static let bundleID = "com.hearth.app.sidebyside-test"
    static var isActive: Bool {
        Bundle.main.bundleIdentifier == bundleID && Bundle.main.object(forInfoDictionaryKey: "HearthSideBySideTest") as? Bool == true
    }
    static let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        .appendingPathComponent("Hearth Test", isDirectory: true)
    static var model: String { UserDefaults.standard.string(forKey: "HearthTestModel") ?? "qwen4:35b-a3b" }
    static func line(_ message: FirstLocalChatMessage) -> String {
        (message.role == "user" ? "You: " : "Hearth: ") + message.content
    }
    static var commit: String {
        (Bundle.main.url(forResource: "source-revision", withExtension: "txt").flatMap { try? String(contentsOf: $0, encoding: .utf8) } ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }
}

struct SideBySideTestApp: App {
    var body: some Scene {
        Window("Hearth Test", id: "side-by-side-test") { SideBySideTestChat() }
            .defaultSize(width: 560, height: 520)
    }
}

/// Chat over the existing verified local Ollama route only. Synthetic history stays in `SideBySideTest.support`.
struct SideBySideTestChat: View {
    @State private var messages = FirstLocalChatHistory.load(from: SideBySideTest.support)
    @State private var draft = ""
    @State private var status = ""
    @State private var busy = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            DisclosureGroup("Debug") {
                Text("Source revision: \(SideBySideTest.commit.isEmpty ? "Not stamped" : SideBySideTest.commit)")
                    .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                Text("Model: \(SideBySideTest.model)")
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 8) {
                    ForEach(Array(messages.enumerated()), id: \.offset) { _, message in
                        Text(SideBySideTest.line(message)).textSelection(.enabled)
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
        guard !busy, !text.isEmpty else { return }
        busy = true; draft = ""; status = "Waiting for the local model…"
        Task { @MainActor in
            defer { busy = false }
            do {
                let reply = try await OllamaService.localReply(
                    model: SideBySideTest.model, messages: messages + [.init(role: "user", content: text)])
                messages = try await FirstLocalChatHistory.save(user: text, reply: reply, to: SideBySideTest.support)
                status = ""
            } catch {
                status = "Local chat is unavailable: \(error.localizedDescription)"
            }
        }
    }
}
