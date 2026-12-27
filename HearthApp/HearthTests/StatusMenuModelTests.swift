#if os(macOS)
import XCTest
@testable import Hearth

@MainActor
final class StatusMenuModelTests: XCTestCase {
    func testMenuItemsDaemonStopped() {
        let items = StatusMenuModel.menuItems(daemonRunning: false)
        XCTAssertEqual(items.count, 9)
        XCTAssertEqual(items[0].title, "Resume Hearth")
        XCTAssertEqual(items[0].command, .startDaemon)
        XCTAssertEqual(items[0].outcome, .runsAction(.startDaemon))
        XCTAssertTrue(items[0].isEnabled)
    }

    func testMenuItemsDaemonRunning() {
        let items = StatusMenuModel.menuItems(daemonRunning: true)
        XCTAssertEqual(items[0].title, "Pause Hearth")
        XCTAssertEqual(items[0].command, .stopDaemon)
        XCTAssertEqual(items[0].outcome, .runsAction(.stopDaemon))
    }

    func testSetupWizardAlwaysEnabledAndOpensOnboarding() {
        let items = StatusMenuModel.menuItems(daemonRunning: true)
        guard let setup = items.first(where: { $0.command == .openSetupWizard }) else {
            return XCTFail("Setup wizard item missing")
        }
        XCTAssertEqual(setup.title, "Setup wizard…")
        XCTAssertEqual(setup.outcome, .opensOnboardingWindow)
        XCTAssertTrue(setup.isEnabled)
        XCTAssertNil(setup.disabledReason)
    }

    func testEveryCommandHasExpectedOutcome() {
        let items = StatusMenuModel.menuItems(daemonRunning: false)
        for item in items {
            switch item.command {
            case .startDaemon, .stopDaemon, .runHealthCheck:
                XCTAssertEqual(item.outcome, .runsAction(item.command))
            case .openLogsFolder, .openSettingsEnv:
                XCTAssertEqual(item.outcome, .revealFolder)
            case .openHearthSettings:
                XCTAssertEqual(item.outcome, .opensHearthSettingsWindow)
            case .openSetupWizard:
                XCTAssertEqual(item.outcome, .opensOnboardingWindow)
            case .uninstallKeepData:
                XCTAssertEqual(item.outcome, .uninstallKeepData)
            case .removeEverything:
                XCTAssertEqual(item.outcome, .removeEverything)
            case .quit:
                XCTAssertEqual(item.outcome, .terminatesApp)
            }
        }
    }

    func testOpenSetupWizardSetsOnboardingVisible() {
        UserDefaults.standard.removeObject(forKey: OnboardingStore.completedKey)
        let appState = AppState()
        XCTAssertTrue(appState.showOnboarding)

        UserDefaults.standard.set(true, forKey: OnboardingStore.completedKey)
        let completedState = AppState()
        XCTAssertFalse(completedState.showOnboarding)

        completedState.openSetupWizard()
        XCTAssertTrue(completedState.showOnboarding)

        UserDefaults.standard.removeObject(forKey: OnboardingStore.completedKey)
    }
}
#endif