import AppKit

@MainActor
final class HearthAppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        let onboardingIncomplete = !UserDefaults.standard.bool(forKey: OnboardingStore.completedKey)
        Self.applyActivationPolicy(onboardingIncomplete: onboardingIncomplete)

        HearthServices.statusBar.install(appState: HearthServices.appState)

        if onboardingIncomplete {
            // Defer so SwiftUI registers the onboarding `Window` scene, then force it on-screen.
            DispatchQueue.main.async {
                Self.presentOnboarding()
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                    HearthAppNavigation.focusOnboardingWindow()
                }
            }
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        let onboardingIncomplete = !UserDefaults.standard.bool(forKey: OnboardingStore.completedKey)
        if onboardingIncomplete {
            Self.presentOnboarding()
            return true
        }
        if MacWorkspace.enabled {
            NotificationCenter.default.post(name: .hearthOpenWorkspace, object: nil)
            return true
        }
        HearthServices.statusBar.toggleStatusMenu()
        NSApp?.activate(ignoringOtherApps: true)
        return true
    }

    static func applyActivationPolicy(onboardingIncomplete: Bool) {
        guard let app = NSApp else { return }
        app.setActivationPolicy(onboardingIncomplete || MacWorkspace.enabled ? .regular : .accessory)
    }

    static func presentOnboarding() {
        guard !UserDefaults.standard.bool(forKey: OnboardingStore.completedKey) else {
            return
        }
        applyActivationPolicy(onboardingIncomplete: true)
        NotificationCenter.default.post(name: .hearthOpenOnboarding, object: nil)
        HearthAppNavigation.focusOnboardingWindow()
    }
}