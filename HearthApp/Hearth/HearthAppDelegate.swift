import AppKit
import UserNotifications

@MainActor
final class HearthAppDelegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    var presentQuitAlert: (NSAlert) -> NSApplication.ModalResponse = { $0.runModal() }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard MacWorkspace.enabled, HearthServices.chats.chats.contains(where: { !$0.draft.isEmpty }) else {
            return .terminateNow
        }
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Discard chat drafts and quit?"
        alert.informativeText = "Drafts in all chats will be lost when you quit. Return to your chats to keep editing."
        alert.addButton(withTitle: "Return to Drafts").keyEquivalent = "\r"
        alert.addButton(withTitle: "Discard and Quit").hasDestructiveAction = true
        if presentQuitAlert(alert) == .alertSecondButtonReturn { return .terminateNow }
        NotificationCenter.default.post(name: .hearthOpenWorkspace, object: nil)
        return .terminateCancel
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let onboardingIncomplete = !UserDefaults.standard.bool(forKey: OnboardingStore.completedKey)
        Self.applyActivationPolicy(onboardingIncomplete: onboardingIncomplete)

        HearthServices.statusBar.install(appState: HearthServices.appState)
        if MacWorkspace.enabled {
            UNUserNotificationCenter.current().delegate = self
            Task { await HearthServices.chats.watchChecks() }
        }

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

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse) async {
        let info = response.notification.request.content.userInfo
        guard let chat = info["chat"] as? String, let update = info["update"] as? String else { return }
        await MainActor.run {
            HearthServices.chats.open(chat: chat, update: update)
            NotificationCenter.default.post(name: .hearthOpenWorkspace, object: nil)
        }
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