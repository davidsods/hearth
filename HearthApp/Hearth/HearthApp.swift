import SwiftUI

@main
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
