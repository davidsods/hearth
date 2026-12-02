import Foundation

/// Written by `scripts/install-dev.sh` — no secrets.
struct InstallState: Codable, Equatable {
    static let fileName = "install-state.json"

    var stateVersion: Int
    var repoPath: String
    var ollamaModel: String
    var tokenPresent: Bool
    var daemonLaunchagentInstalled: Bool
    var devTestInstall: Bool
    var channels: String

    enum CodingKeys: String, CodingKey {
        case stateVersion = "state_version"
        case repoPath = "repo_path"
        case ollamaModel = "ollama_model"
        case tokenPresent = "token_present"
        case daemonLaunchagentInstalled = "daemon_launchagent_installed"
        case devTestInstall = "dev_test_install"
        case channels
    }

    static func load(from appSupport: URL) -> InstallState? {
        let url = appSupport.appendingPathComponent(fileName)
        guard let data = try? Data(contentsOf: url) else { return nil }
        let decoder = JSONDecoder()
        guard let state = try? decoder.decode(InstallState.self, from: data) else { return nil }
        guard state.stateVersion == 1, !state.repoPath.isEmpty else { return nil }
        return state
    }
}