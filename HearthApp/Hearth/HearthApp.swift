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
        .defaultSize(width: 440, height: 260)
        .defaultLaunchBehavior(.suppressed)
    }
}