import SwiftUI

/// Opens or closes the onboarding window from AppState / AppKit notifications.
struct LaunchWindowCoordinator: View {
    @Environment(\.openWindow) private var openWindow
    @Environment(\.dismissWindow) private var dismissWindow
    @EnvironmentObject private var appState: AppState

    var body: some View {
        Color.clear
            .frame(width: 0, height: 0)
            .onChange(of: appState.showOnboarding) { _, show in
                if show {
                    presentOnboardingWindow()
                } else {
                    dismissOnboardingWindow()
                    presentWorkspace()
                }
            }
            .onReceive(NotificationCenter.default.publisher(for: .hearthOpenOnboarding)) { _ in
                presentOnboardingWindow()
            }
            .onReceive(NotificationCenter.default.publisher(for: .hearthOpenWorkspace)) { _ in
                presentWorkspace()
            }
            .onReceive(NotificationCenter.default.publisher(for: .hearthOpenSettings)) { _ in
                openWindow(id: "hearth-settings")
                DispatchQueue.main.async {
                    HearthAppNavigation.focusHearthSettingsWindow()
                }
            }
    }

    private func presentWorkspace() {
        guard appState.canOpenWorkspace else { return }
        openWindow(id: MacWorkspace.windowID)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func presentOnboardingWindow() {
        openWindow(id: "onboarding")
        DispatchQueue.main.async {
            HearthAppNavigation.focusOnboardingWindow()
        }
    }

    private func dismissOnboardingWindow() {
        dismissWindow(id: "onboarding")
        HearthAppDelegate.applyActivationPolicy(onboardingIncomplete: false)
        DispatchQueue.main.async {
            HearthAppNavigation.closeOnboardingWindowsIfPresent()
        }
    }
}