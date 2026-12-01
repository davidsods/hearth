#if os(macOS)
import XCTest
@testable import Hearth

final class MockAppleScriptRunner: AppleScriptRunning, @unchecked Sendable {
    var result: AppleScriptRunResult = .denied
    var scripts: [String] = []

    func run(script: String) async -> AppleScriptRunResult {
        scripts.append(script)
        return result
    }
}

final class IMessagePermissionCheckerTests: XCTestCase {
    func testSystemSettingsURLsUseExactPrivacyPanes() {
        XCTAssertEqual(
            IMessageSystemSettingsLink.fullDiskAccess.absoluteString,
            "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
        )
        XCTAssertEqual(
            IMessageSystemSettingsLink.automation.absoluteString,
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation"
        )
    }

    func testEvaluateWhenAutomationGranted() async {
        let runner = MockAppleScriptRunner()
        runner.result = .success
        let checker = IMessagePermissionChecker(runner: runner)
        let status = await checker.evaluate()
        XCTAssertTrue(runner.scripts.first?.contains("tell application \"Messages\"") == true)
        XCTAssertEqual(status.automationOK, true)
    }

    func testEvaluateWhenAutomationDenied() async {
        let runner = MockAppleScriptRunner()
        runner.result = .denied
        let checker = IMessagePermissionChecker(runner: runner)
        let status = await checker.evaluate()
        XCTAssertEqual(status.automationOK, false)
        XCTAssertTrue(status.automationDetail.localizedCaseInsensitiveContains("Automation"))
    }

    func testPermissionStatusAllGranted() {
        let status = IMessagePermissionStatus(
            fullDiskAccessOK: true,
            automationOK: true,
            chatDBDetail: "ok",
            automationDetail: "ok"
        )
        XCTAssertTrue(status.allGranted)
    }
}
#endif