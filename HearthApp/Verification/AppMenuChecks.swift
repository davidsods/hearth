import SwiftUI

// Compile the real App scenes and commands with inert content and services.
@MainActor final class AppState: ObservableObject {
    @Published var showOnboarding = CommandLine.arguments.contains("welcome")
    var canOpenWorkspace: Bool { MacWorkspace.enabled && !showOnboarding }
}
@MainActor enum HearthServices {
    static let appState = AppState()
    static let chats: Void = ()
}
// Inert stand-ins for the local chat route used by the HEA-687 side-by-side test window.
struct FirstLocalChatMessage { let role: String; let content: String }
enum FirstLocalChatHistory {
    static func load(from directory: URL) -> [FirstLocalChatMessage] { [] }
    @MainActor static func save(user: String, reply: FirstLocalChatMessage, to directory: URL) async throws -> [FirstLocalChatMessage] { [] }
}
enum OllamaService {
    static func localReply(model: String, messages: [FirstLocalChatMessage]) async throws -> FirstLocalChatMessage { messages[0] }
}
enum AutoUpdateController { static func checkForUpdatesIfNeeded() {} }
enum FirstLaunch { static func isActive() -> Bool { false } }
struct SettingsNavigation {}
struct FirstLaunchView: View { var body: some View { Color.clear } }
typealias OnboardingView = FirstLaunchView
struct MacWorkspace: View {
    static let enabled = !CommandLine.arguments.contains("disabled")
    static let windowID = "mac-workspace"
    let store: Void
    let navigation: SettingsNavigation
    var body: some View { Color.clear }
}
struct HearthSettingsView: View {
    let navigation: SettingsNavigation
    var body: some View { Color.clear }
}

struct InvisibleLifecycleHost: View {
    @Environment(\.openWindow) private var openWindow
    var body: some View {
        Color.clear.task {
            if HearthServices.appState.canOpenWorkspace { openWindow(id: MacWorkspace.windowID) }
            if HearthServices.appState.showOnboarding { openWindow(id: "onboarding") }
        }.onReceive(NotificationCenter.default.publisher(for: .hearthOpenSettings)) { _ in
            HearthAppDelegate.settingsRequests += 1
            openWindow(id: "hearth-settings")
        }
    }
}

@MainActor final class HearthAppDelegate: NSObject, NSApplicationDelegate {
    static var settingsRequests = 0

    func applicationWillFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.prohibited)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        Task { @MainActor in
            do { try await check() }
            catch { fatalError("App menu check failed: \(error)") }
            exit(0)
        }
    }

    func check() async throws {
        func settle() async throws { try await Task.sleep(for: .milliseconds(450)) }
        try await settle()
        guard let menu = NSApp.mainMenu, let appMenu = menu.items.first?.submenu else { fatalError("Missing app menu") }
        precondition(NSApp.activationPolicy() == .prohibited)
        // A background-only test bundle does not open launch windows automatically.
        if !NSApp.windows.contains(where: { $0.title == "Hearth" }) {
            let windows = menu.items.compactMap(\.submenu).first { $0.indexOfItem(withTitle: "Hearth settings") >= 0 }!
            windows.performActionForItem(at: windows.indexOfItem(withTitle: "Hearth"))
            try await settle()
        }
        let settings = appMenu.items.filter { $0.keyEquivalent == "," && $0.keyEquivalentModifierMask == .command }
        precondition(settings.count == 1 && settings[0].title == "Settings…")
        let help = menu.items.last!.submenu!.items.filter { $0.title == "Hearth Help" }
        precondition(help.count == 1)
        let item = help[0]
        precondition(item.isEnabled)
        item.menu!.performActionForItem(at: item.menu!.index(of: item))
        try await settle()
        precondition(NSApp.windows.filter { $0.title == "Hearth Help" }.count == 1)
        let state = HearthServices.appState
        let content = HearthHelp(workspace: state.canOpenWorkspace, onboarding: state.showOnboarding)
            .guidance.joined(separator: " ")
        precondition(content.contains("New Chat") == state.canOpenWorkspace)
        precondition(content.contains("Connections") == state.canOpenWorkspace)
        precondition(content.contains("welcome window") == state.showOnboarding)
        precondition(Self.settingsRequests == 0)
        var titles = ["Hearth", "Hearth Help", "Hearth settings"]
        if state.showOnboarding { titles.append("Welcome to Hearth") }
        if state.canOpenWorkspace { titles.append("Hearth Workspace") }
        for title in titles {
            guard let window = NSApp.windows.first(where: { $0.title == title }) else { fatalError("Missing \(title)") }
            // Target each real scene window without activating the background process.
            let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command,
                                        timestamp: 0, windowNumber: window.windowNumber, context: nil,
                                        characters: ",", charactersIgnoringModifiers: ",", isARepeat: false, keyCode: 43)!
            precondition(event.window === window)
            let before = Self.settingsRequests
            precondition(window.performKeyEquivalent(with: event) || menu.performKeyEquivalent(with: event))
            try await settle()
            precondition(Self.settingsRequests == before + 1)
            precondition(NSApp.windows.filter { $0.title == "Hearth settings" }.count == 1)
            print("Verified", title)
        }
    }
}
