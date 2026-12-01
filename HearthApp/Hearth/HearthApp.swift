import SwiftUI

@main
struct HearthApp: App {
    @StateObject private var appState = AppState()

    init() {
        AutoUpdateController.checkForUpdatesIfNeeded()
    }

    var body: some Scene {
        MenuBarExtra("Hearth", systemImage: appState.statusIcon) {
            StatusMenuView()
                .environmentObject(appState)
        }
        .menuBarExtraStyle(.window)

        Window("Welcome to Hearth", id: "onboarding") {
            OnboardingView()
                .environmentObject(appState)
        }
        .defaultSize(width: 520, height: 560)
    }
}