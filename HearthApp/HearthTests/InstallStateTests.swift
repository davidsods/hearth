#if os(macOS)
import XCTest
@testable import Hearth

final class InstallStateTests: XCTestCase {
    func testDecodeInstallState() throws {
        let json = """
        {
          "state_version": 1,
          "repo_path": "/Users/test/hearth",
          "ollama_model": "llama3.2",
          "token_present": true,
          "daemon_launchagent_installed": false,
          "dev_test_install": true,
          "channels": "telegram-only"
        }
        """.data(using: .utf8)!
        let state = try JSONDecoder().decode(InstallState.self, from: json)
        XCTAssertEqual(state.stateVersion, 1)
        XCTAssertEqual(state.repoPath, "/Users/test/hearth")
        XCTAssertEqual(state.ollamaModel, "llama3.2")
        XCTAssertTrue(state.tokenPresent)
        XCTAssertFalse(state.daemonLaunchagentInstalled)
    }
}
#endif