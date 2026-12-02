import SwiftUI

@main
struct HearthApp: App {
    @NSApplicationDelegateAdaptor(HearthAppDelegate.self) private var appDelegate
    @ObservedObject private var appState = HearthServices.appState

    init() {
        AutoUpdateController.checkForUpdatesIfNeeded()
    }

    var body: some Scene {
        Window("Welcome to Hearth", id: "onboarding") {
            OnboardingView()
                .environmentObject(appState)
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
    }
}