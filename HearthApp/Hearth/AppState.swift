import AppKit
import Foundation
import SwiftUI

@MainActor
final class AppState: ObservableObject {
    @Published var lastError: String?
    @Published var showOnboarding: Bool
    @Published var hearthStatus: HearthStatusSnapshot = .unknown
    @Published private(set) var daemonProcessLive = false

    private let daemon = DaemonManager.shared
    private let paths = HearthPaths.shared
    private var refreshTimer: Timer?
    private var statusRefreshInFlight = false
    private var didOfferSelfHeal = false

    init() {
        let completed = UserDefaults.standard.bool(forKey: OnboardingStore.completedKey)
        showOnboarding = !completed
        if FirstLaunch.isActive() { return }
        // Unit tests construct AppState. Skip launchd so a test run does not bootout
        // a developer's agents. The real app stops whichever engine is not selected.
        // hearth-nb stays off unless the engine setting selects it, and the classic
        // daemon is not removed until that engine passes its health check.
        if ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] == nil {
            daemon.stopUnselectedEnginesAtLaunch { [weak self] message in
                self?.lastError = message
            }
        }
        if completed {
            refreshStatus()
            startPolling()
        }
    }

    var daemonRunning: Bool {
        daemonProcessLive
    }

    var statusIcon: String {
        switch hearthStatus.state {
        case .working:
            return "flame.fill"
        case .starting:
            return "flame"
        case .needsAttention:
            return "exclamationmark.triangle.fill"
        case .off:
            return showOnboarding ? "flame" : "flame.circle"
        }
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
        guard !statusRefreshInFlight else { return }
        statusRefreshInFlight = true
        Task { @MainActor in
            defer { statusRefreshInFlight = false }
            await runStatus(refreshOnly: true)
        }
    }

    var canOpenWorkspace: Bool { MacWorkspace.enabled && !showOnboarding }

    func finishFirstLaunch(_ flow: FirstLaunchFlow) {
        flow.finish {
            if MacWorkspace.enabled { completeOnboarding() }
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
        await runStatus(refreshOnly: false)
    }

    func applyEngineSelection(_ kind: HearthEngineKind) async {
        let resolved: HearthEngineKind = HearthNbCutoverStore.isEnabled() ? kind : .legacy
        let onboardingDone = UserDefaults.standard.bool(forKey: OnboardingStore.completedKey)
        if resolved != .nb {
            do {
                try await daemon.rollbackToLegacyEngine()
            } catch {
                lastError = error.localizedDescription
            }
            if onboardingDone {
                do {
                    try await daemon.loadLaunchAgent()
                } catch {
                    lastError = error.localizedDescription
                }
            }
            await runStatus(refreshOnly: true)
            return
        }
        let nb = HearthEngineConfig(kind: .nb)
        if !daemon.environmentIsInstalled(nb), onboardingDone {
            let root = paths.bundledNbRoot()
                ?? InstallState.load(from: paths.appSupportDirectory).map {
                    URL(fileURLWithPath: $0.repoPath, isDirectory: true)
                }
                ?? paths.defaultRepoRootFromBundle()
            if let root {
                do {
                    try await daemon.bootstrapNbEnvironment(repoRoot: root)
                } catch {
                    lastError = error.localizedDescription
                    return
                }
            }
        }
        // loadLaunchAgent health-checks hearth-nb before it stops com.hearth.daemon.
        if onboardingDone, daemon.environmentIsInstalled(nb) {
            do {
                try await daemon.loadLaunchAgent()
                if resolved == .nb {
                    try await daemon.waitForStableDaemon()
                    guard await daemon.isDaemonProcessRunning() else {
                        lastError = await daemon.humanDaemonFailureMessage()
                        return
                    }
                }
            } catch {
                lastError = error.localizedDescription
            }
        }
        await runStatus(refreshOnly: true)
    }

    private func runStatus(refreshOnly: Bool) async {
        daemonProcessLive = await daemon.isDaemonProcessRunning()
        guard daemon.environmentIsInstalled(HearthEngineConfig.current()) else {
            hearthStatus = HearthStatusSnapshot(
                state: daemonRunning ? .starting : .off,
                summary: "Hearth environment is not installed yet.",
                fixAction: "setup_wizard",
                fixLabel: "Open setup wizard",
                crashLoop: false
            )
            return
        }
        do {
            let output = try await daemon.runStatus()
            if let data = output.data(using: .utf8),
               let parsed = HearthStatusSnapshot.parse(jsonData: data) {
                hearthStatus = parsed
                if parsed.state == .working {
                    lastError = nil
                } else if parsed.state == .needsAttention {
                    lastError = parsed.summary
                }
                if !refreshOnly {
                    didOfferSelfHeal = false
                }
                maybeSelfHealOnce()
            } else {
                hearthStatus = HearthStatusSnapshot(
                    state: .needsAttention,
                    summary: String(output.prefix(240)),
                    fixAction: "open_logs",
                    fixLabel: "Open logs",
                    crashLoop: false
                )
            }
        } catch {
            hearthStatus = HearthStatusSnapshot(
                state: daemonRunning ? .needsAttention : .off,
                summary: error.localizedDescription,
                fixAction: "open_logs",
                fixLabel: "Open logs",
                crashLoop: false
            )
            lastError = await daemon.humanDaemonFailureMessage()
        }
    }

    private func maybeSelfHealOnce() {
        guard !didOfferSelfHeal else { return }
        guard hearthStatus.state == .needsAttention else { return }
        switch hearthStatus.fixAction {
        case "start_ollama":
            didOfferSelfHeal = true
            HearthSelfHeal.startOllamaOnce()
            hearthStatus = HearthStatusSnapshot(
                state: hearthStatus.state,
                summary: "Starting Ollama once — rechecking in a few seconds.",
                fixAction: hearthStatus.fixAction,
                fixLabel: hearthStatus.fixLabel,
                crashLoop: hearthStatus.crashLoop
            )
        default:
            break
        }
    }

    func applyPrimaryFix() {
        switch hearthStatus.fixAction {
        case "start_ollama":
            HearthSelfHeal.startOllamaOnce()
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: 3_000_000_000)
                await runStatus(refreshOnly: true)
            }
        case "restart_daemon":
            restartDaemon()
        case "open_logs":
            revealLogs()
        case "setup_wizard":
            openSetupWizard()
        default:
            Task { await runDoctor() }
        }
    }

    func bootstrapAndStart(config: OnboardingStore) async {
        lastError = nil
        hearthStatus = HearthStatusSnapshot(
            state: .starting,
            summary: "Installing…",
            fixAction: "none",
            fixLabel: "",
            crashLoop: false
        )
        do {
            try await daemon.bootstrapEnvironment(repoRoot: config.repoRootURL)
            try EnvConfigStore.shared.write(config: config)
            try daemon.writeLaunchAgentPlist()
            try await daemon.loadLaunchAgent()
            try await daemon.waitForStableDaemon()
            await runStatus(refreshOnly: false)
            guard await daemon.isDaemonProcessRunning() else {
                lastError = await daemon.humanDaemonFailureMessage()
                hearthStatus = HearthStatusSnapshot(
                    state: .needsAttention,
                    summary: "Install finished but daemon is not running.",
                    fixAction: "open_logs",
                    fixLabel: "Open logs",
                    crashLoop: false
                )
                return
            }
            guard hearthStatus.state == .working || hearthStatus.state == .starting else {
                return
            }
            completeOnboarding()
        } catch {
            lastError = error.localizedDescription
            if lastError == nil || lastError?.isEmpty == true {
                lastError = await daemon.humanDaemonFailureMessage()
            }
            hearthStatus = HearthStatusSnapshot(
                state: .needsAttention,
                summary: "Install did not complete.",
                fixAction: "open_logs",
                fixLabel: "Open logs",
                crashLoop: false
            )
        }
    }

    func stopDaemon() {
        Task { @MainActor in
            do {
                try await daemon.unloadLaunchAgent()
            } catch {
                lastError = error.localizedDescription
            }
            await runStatus(refreshOnly: true)
        }
    }

    func startDaemon() {
        Task { @MainActor in
            do {
                try await daemon.loadLaunchAgent()
            } catch {
                lastError = error.localizedDescription
            }
            await runStatus(refreshOnly: true)
        }
    }

    private func restartDaemon() {
        Task { @MainActor in
            do {
                try await daemon.unloadLaunchAgent()
                try await daemon.loadLaunchAgent()
            } catch {
                lastError = error.localizedDescription
            }
            try? await Task.sleep(nanoseconds: 2_000_000_000)
            await runStatus(refreshOnly: true)
        }
    }

    func revealLogs() {
        NSWorkspace.shared.open(paths.logsDirectory)
    }

    func revealEnv() {
        NSWorkspace.shared.activateFileViewerSelecting([paths.envFile])
    }

    /// Opens the Welcome onboarding window from the menu bar, even after setup has completed.
    func openSetupWizard() {
        HearthAppDelegate.applyActivationPolicy(onboardingIncomplete: true)
        showOnboarding = true
        NotificationCenter.default.post(name: .hearthOpenOnboarding, object: nil)
    }

    func runUninstallKeepData() async {
        if let message = await HearthUninstallService.confirmThenRun(mode: .keepData, removeOllamaModels: false) {
            lastError = message
        }
    }

    func runRemoveEverything() async {
        let ollamaAlert = NSAlert()
        ollamaAlert.messageText = "Remove Ollama models?"
        ollamaAlert.informativeText = "Hearth can delete the installer-pulled model to free disk space. Skip to keep models on disk."
        ollamaAlert.addButton(withTitle: "Keep models")
        ollamaAlert.addButton(withTitle: "Remove models")
        let removeModels = ollamaAlert.runModal() == .alertSecondButtonReturn
        if let message = await HearthUninstallService.confirmThenRun(
            mode: .removeEverything,
            removeOllamaModels: removeModels
        ) {
            lastError = message
        }
    }
}