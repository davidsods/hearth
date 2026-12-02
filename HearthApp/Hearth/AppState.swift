import Foundation
import SwiftUI

@MainActor
final class AppState: ObservableObject {
    @Published var daemonRunning = false
    @Published var lastError: String?
    @Published var doctorSummary: String = "Not checked yet"
    @Published var showOnboarding: Bool

    private let daemon = DaemonManager.shared
    private let paths = HearthPaths.shared
    private var refreshTimer: Timer?

    init() {
        let completed = UserDefaults.standard.bool(forKey: OnboardingStore.completedKey)
        showOnboarding = !completed
        // Regular vs accessory activation is applied in applicationDidFinishLaunching (not here).
        if completed {
            refreshStatus()
            startPolling()
        }
    }

    var statusIcon: String {
        if daemonRunning {
            return "flame.fill"
        }
        if showOnboarding {
            return "flame"
        }
        return "flame.circle"
    }

    func startPolling() {
        refreshTimer?.invalidate()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.refreshStatus()
            }
        }
    }

    func refreshStatus() {
        daemonRunning = daemon.isDaemonProcessRunning()
        if daemonRunning {
            if doctorSummary.hasPrefix("Config OK but daemon") {
                doctorSummary = "Not checked yet"
            }
            return
        }
        let tail = daemon.readRecentStderrTail()
        if let tail, !tail.isEmpty {
            lastError = tail
        }
    }

    func completeOnboarding() {
        UserDefaults.standard.set(true, forKey: OnboardingStore.completedKey)
        showOnboarding = false
        HearthAppDelegate.applyActivationPolicy(onboardingIncomplete: false)
        HearthAppNavigation.closeOnboardingWindowsIfPresent()
        refreshStatus()
        startPolling()
    }

    func runDoctor() async {
        refreshStatus()
        do {
            let output = try await daemon.runDoctor()
            let daemonUp = daemon.isDaemonProcessRunning()
            if let data = output.data(using: .utf8),
               let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let ok = json["ok"] as? Bool {
                if ok && daemonUp {
                    doctorSummary = "All checks passed"
                    lastError = nil
                } else if ok && !daemonUp {
                    doctorSummary = "Config OK but daemon is not running"
                    lastError = daemon.humanDaemonFailureMessage()
                } else {
                    doctorSummary = "Some checks failed — see logs"
                    if !daemonUp {
                        lastError = daemon.humanDaemonFailureMessage()
                    }
                }
            } else {
                doctorSummary = String(output.prefix(240))
            }
        } catch {
            doctorSummary = error.localizedDescription
            if !daemon.isDaemonProcessRunning() {
                lastError = daemon.humanDaemonFailureMessage()
            }
        }
    }

    func bootstrapAndStart(config: OnboardingStore) async {
        lastError = nil
        doctorSummary = "Installing…"
        do {
            try await daemon.bootstrapEnvironment(repoRoot: config.repoRootURL)
            try EnvConfigStore.shared.write(config: config)
            try daemon.writeLaunchAgentPlist()
            try daemon.loadLaunchAgent()
            try await daemon.waitForStableDaemon()
            await runDoctor()
            guard daemon.isDaemonProcessRunning() else {
                lastError = daemon.humanDaemonFailureMessage()
                doctorSummary = "Install finished but daemon is not running"
                refreshStatus()
                return
            }
            guard doctorSummary == "All checks passed" else {
                refreshStatus()
                return
            }
            completeOnboarding()
        } catch {
            lastError = error.localizedDescription
            if lastError == nil || lastError?.isEmpty == true {
                lastError = daemon.humanDaemonFailureMessage()
            }
            doctorSummary = "Install did not complete"
        }
        refreshStatus()
    }

    func stopDaemon() {
        do {
            try daemon.unloadLaunchAgent()
        } catch {
            lastError = error.localizedDescription
        }
        refreshStatus()
    }

    func startDaemon() {
        do {
            try daemon.loadLaunchAgent()
        } catch {
            lastError = error.localizedDescription
        }
        refreshStatus()
    }

    func revealLogs() {
        NSWorkspace.shared.open(paths.logsDirectory)
    }

    func revealEnv() {
        NSWorkspace.shared.open(paths.appSupportDirectory)
    }
}