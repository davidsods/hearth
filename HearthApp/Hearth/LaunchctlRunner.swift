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
    private(set) var invokedOnMainThread: [Bool] = []
    var responses: [String: String] = [:]
    var throwLabels: Set<String> = []
    /// Targets that stay "loaded" after bootout/disable, so exclusivity checks can fail closed.
    var ignoreBootoutTargets: Set<String> = []
    /// `bootstrap` throws for these targets (e.g. Bootstrap failed: 5 while the job is already loaded).
    var bootstrapFailTargets: Set<String> = []
    var bootstrapFailMessage: String = "Bootstrap failed: 5: Input/output error"
    /// When set, each launchctl capture sleeps off the caller thread (tests only).
    var artificialCaptureDelayNanoseconds: UInt64 = 0
    private var unloadedTargets: Set<String> = []

    func capture(executable: String, arguments: [String]) throws -> String {
        calls.append((executable, arguments))
        invokedOnMainThread.append(Thread.isMainThread)
        if artificialCaptureDelayNanoseconds > 0 {
            Thread.sleep(forTimeInterval: Double(artificialCaptureDelayNanoseconds) / 1_000_000_000)
        }
        guard executable == "/bin/launchctl" else { return "" }
        let action = arguments.first ?? ""
        let target = arguments.count >= 2 ? arguments[1] : ""
        if action == "bootout" || action == "disable" {
            if !ignoreBootoutTargets.contains(target) {
                unloadedTargets.insert(target)
            }
            return ""
        }
        if action == "bootstrap" {
            if bootstrapFailTargets.contains(target) {
                throw DaemonManagerError.launchctlFailed(bootstrapFailMessage)
            }
            return ""
        }
        if action == "print" {
            if throwLabels.contains(target) || unloadedTargets.contains(target) {
                throw DaemonManagerError.launchctlFailed("not found")
            }
            return responses[target] ?? ""
        }
        return ""
    }
}