import AppKit

extension Notification.Name {
    static let hearthOpenOnboarding = Notification.Name("hearth.openOnboarding")
}

enum HearthAppNavigation {
    @MainActor
    static func focusOnboardingWindow(retry: Int = 0) {
        guard let app = NSApp else {
            guard retry < 8 else { return }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                focusOnboardingWindow(retry: retry + 1)
            }
            return
        }
        app.setActivationPolicy(.regular)
        app.activate(ignoringOtherApps: true)
        let welcome = "Welcome to Hearth"
        for window in app.windows where window.title == welcome {
            window.orderFrontRegardless()
            window.makeKeyAndOrderFront(nil)
        }
        if app.windows.contains(where: { $0.title == welcome }) {
            return
        }
        guard retry < 8 else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
            focusOnboardingWindow(retry: retry + 1)
        }
    }

    @MainActor
    static func closeOnboardingWindowsIfPresent() {
        guard let app = NSApp else { return }
        let welcome = "Welcome to Hearth"
        for window in app.windows where window.title == welcome {
            window.orderOut(nil)
            window.close()
        }
    }
}