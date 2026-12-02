import AppKit

extension Notification.Name {
    static let hearthOpenOnboarding = Notification.Name("hearth.openOnboarding")
}

enum HearthAppNavigation {
    @MainActor
    static func focusOnboardingWindow(retry: Int = 0) {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
        let welcome = "Welcome to Hearth"
        for window in NSApp.windows where window.title == welcome {
            window.orderFrontRegardless()
            window.makeKeyAndOrderFront(nil)
        }
        if NSApp.windows.contains(where: { $0.title == welcome }) {
            return
        }
        guard retry < 8 else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
            focusOnboardingWindow(retry: retry + 1)
        }
    }
}