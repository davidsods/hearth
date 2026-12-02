import AppKit

extension Notification.Name {
    static let hearthOpenOnboarding = Notification.Name("hearth.openOnboarding")
}

enum HearthAppNavigation {
    @MainActor
    static func focusOnboardingWindow() {
        NSApp.activate(ignoringOtherApps: true)
        if let window = NSApp.windows.first(where: { $0.title == "Welcome to Hearth" }) {
            window.makeKeyAndOrderFront(nil)
        }
    }
}