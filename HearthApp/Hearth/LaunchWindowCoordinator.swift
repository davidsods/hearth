import SwiftUI

/// Opens the onboarding window when AppKit posts `hearthOpenOnboarding` (launch, Dock click, menu).
struct LaunchWindowCoordinator: View {
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        Color.clear
            .frame(width: 0, height: 0)
            .onReceive(NotificationCenter.default.publisher(for: .hearthOpenOnboarding)) { _ in
                openWindow(id: "onboarding")
                DispatchQueue.main.async {
                    HearthAppNavigation.focusOnboardingWindow()
                }
            }
    }
}