import AppKit
import UserNotifications

@MainActor
final class HearthAppDelegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if MacWorkspace.enabled { HearthServices.chats.prepareToQuit() }
        if let modal = sender.modalWindow {
            sender.abortModal()
            modal.orderOut(nil)
        }
        for window in sender.windows {
            for sheet in window.sheets.reversed() {
                window.endSheet(sheet, returnCode: .cancel)
                sheet.orderOut(nil)
            }
        }
        return .terminateNow
    }

    @objc private func allowTerminationWithWindow(_ notification: Notification) {
        guard let window = notification.object as? NSWindow else { return }
        if window.preventsApplicationTerminationWhenModal {
            window.preventsApplicationTerminationWhenModal = false
        }
        for sheet in window.sheets where sheet.preventsApplicationTerminationWhenModal {
            sheet.preventsApplicationTerminationWhenModal = false
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        // AppKit can reject Quit before calling the delegate when a presentation blocks it.
        for name in [NSWindow.didBecomeKeyNotification, NSWindow.didUpdateNotification] {
            NotificationCenter.default.addObserver(self, selector: #selector(allowTerminationWithWindow(_:)),
                                                   name: name, object: nil)
        }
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