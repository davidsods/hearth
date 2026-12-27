import AppKit
import Foundation

/// Menu-bar commands used by `StatusMenuView` and unit tests.
enum StatusMenuCommand: String, CaseIterable, Equatable {
    case startDaemon
    case stopDaemon
    case runHealthCheck
    case openLogsFolder
    case openSettingsEnv
    case openHearthSettings
    case openSetupWizard
    case uninstallKeepData
    case removeEverything
    case quit

    enum Location { case menu, advanced, uninstall }

    var location: Location {
        switch self {
        case .startDaemon, .stopDaemon, .openHearthSettings, .quit: return .menu
        case .runHealthCheck, .openLogsFolder, .openSettingsEnv, .openSetupWizard: return .advanced
        case .uninstallKeepData, .removeEverything: return .uninstall
        }
    }
}

enum StatusMenuOutcome: Equatable {
    case runsAction(StatusMenuCommand)
    case opensOnboardingWindow
    case opensHearthSettingsWindow
    case revealFolder
    case uninstallKeepData
    case removeEverything
    case terminatesApp
}

struct StatusMenuItemSpec: Equatable {
    let title: String
    let command: StatusMenuCommand
    let outcome: StatusMenuOutcome
    let isEnabled: Bool
    let disabledReason: String?
}

@MainActor
enum StatusMenuModel {
    static func menuItems(daemonRunning: Bool) -> [StatusMenuItemSpec] {
        [
            StatusMenuItemSpec(
                title: daemonRunning ? "Pause Hearth" : "Resume Hearth",
                command: daemonRunning ? .stopDaemon : .startDaemon,
                outcome: .runsAction(daemonRunning ? .stopDaemon : .startDaemon),
                isEnabled: true,
                disabledReason: nil
            ),
            StatusMenuItemSpec(
                title: "Run health check",
                command: .runHealthCheck,
                outcome: .runsAction(.runHealthCheck),
                isEnabled: true,
                disabledReason: nil
            ),
            StatusMenuItemSpec(
                title: "Open logs folder",
                command: .openLogsFolder,
                outcome: .revealFolder,
                isEnabled: true,
                disabledReason: nil
            ),
            StatusMenuItemSpec(
                title: "Hearth settings…",
                command: .openHearthSettings,
                outcome: .opensHearthSettingsWindow,
                isEnabled: true,
                disabledReason: nil
            ),
            StatusMenuItemSpec(
                title: "Show .env in Finder",
                command: .openSettingsEnv,
                outcome: .revealFolder,
                isEnabled: true,
                disabledReason: nil
            ),
            StatusMenuItemSpec(
                title: "Setup wizard…",
                command: .openSetupWizard,
                outcome: .opensOnboardingWindow,
                isEnabled: true,
                disabledReason: nil
            ),
            StatusMenuItemSpec(
                title: "Uninstall, keep my data…",
                command: .uninstallKeepData,
                outcome: .uninstallKeepData,
                isEnabled: true,
                disabledReason: nil
            ),
            StatusMenuItemSpec(
                title: "Remove everything…",
                command: .removeEverything,
                outcome: .removeEverything,
                isEnabled: true,
                disabledReason: nil
            ),
            StatusMenuItemSpec(
                title: "Quit Hearth",
                command: .quit,
                outcome: .terminatesApp,
                isEnabled: true,
                disabledReason: nil
            ),
        ]
    }

    static func perform(_ command: StatusMenuCommand, appState: AppState) {
        switch command {
        case .startDaemon:
            appState.startDaemon()
        case .stopDaemon:
            appState.stopDaemon()
        case .runHealthCheck:
            Task { await appState.runDoctor() }
        case .openLogsFolder:
            appState.revealLogs()
        case .openHearthSettings:
            HearthAppNavigation.openHearthSettings()
        case .openSettingsEnv:
            appState.revealEnv()
        case .openSetupWizard:
            appState.openSetupWizard()
        case .uninstallKeepData:
            Task { await appState.runUninstallKeepData() }
        case .removeEverything:
            Task { await appState.runRemoveEverything() }
        case .quit:
            NSApplication.shared.terminate(nil)
        }
    }
}