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
        if showOnboarding {
            HearthAppDelegate.applyActivationPolicy(onboardingIncomplete: true)
        }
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
        daemonRunning = daemon.isLaunchAgentLoaded()
        lastError = daemon.readRecentStderrTail()
    }

    func completeOnboarding() {
        UserDefaults.standard.set(true, forKey: OnboardingStore.completedKey)
        showOnboarding = false
        HearthAppDelegate.applyActivationPolicy(onboardingIncomplete: false)
        refreshStatus()
        startPolling()
    }

    func runDoctor() async {
        do {
            let output = try await daemon.runDoctor()
            if let data = output.data(using: .utf8),
               let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let ok = json["ok"] as? Bool {
                doctorSummary = ok ? "All checks passed" : "Some checks failed — see logs"
            } else {
                doctorSummary = String(output.prefix(240))
            }
        } catch {
            doctorSummary = error.localizedDescription
        }
    }

    func bootstrapAndStart(config: OnboardingStore) async {
        lastError = nil
        do {
            try await daemon.bootstrapEnvironment(repoRoot: config.repoRootURL)
            try EnvConfigStore.shared.write(config: config)
            try daemon.writeLaunchAgentPlist()
            try daemon.loadLaunchAgent()
            await runDoctor()
            completeOnboarding()
        } catch {
            lastError = error.localizedDescription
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