import Foundation

protocol LaunchctlRunning {
    func capture(executable: String, arguments: [String]) throws -> String
}

struct SystemLaunchctlRunner: LaunchctlRunning {
    static let shared = SystemLaunchctlRunner()

    func capture(executable: String, arguments: [String]) throws -> String {
        let pipe = Pipe()
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        process.standardOutput = pipe
        process.standardError = pipe
        try process.run()
        process.waitUntilExit()
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        let text = String(data: data, encoding: .utf8) ?? ""
        if process.terminationStatus != 0 {
            throw DaemonManagerError.launchctlFailed(text)
        }
        return text
    }
}

/// In-memory launchctl for unit tests (never touches the real service domain).
final class FakeLaunchctlRunner: LaunchctlRunning {
    private(set) var calls: [(String, [String])] = []
    var responses: [String: String] = [:]
    var throwLabels: Set<String> = []

    func capture(executable: String, arguments: [String]) throws -> String {
        calls.append((executable, arguments))
        guard executable == "/bin/launchctl" else { return "" }
        if arguments.first == "print", arguments.count >= 2 {
            let label = arguments[1]
            if throwLabels.contains(label) {
                throw DaemonManagerError.launchctlFailed("not found")
            }
            return responses[label] ?? ""
        }
        return ""
    }
}