import Foundation

enum DaemonManagerError: LocalizedError {
    case bootstrapFailed(String)
    case doctorFailed(String)
    case launchctlFailed(String)
    case missingPython

    var errorDescription: String? {
        switch self {
        case .bootstrapFailed(let msg): return "Daemon bootstrap failed: \(msg)"
        case .doctorFailed(let msg): return "Doctor failed: \(msg)"
        case .launchctlFailed(let msg): return "launchctl error: \(msg)"
        case .missingPython: return "python3 was not found on this Mac."
        }
    }
}

final class DaemonManager {
    static let shared = DaemonManager()
    private let paths = HearthPaths.shared

    func bootstrapEnvironment(repoRoot: URL) async throws {
        try paths.ensureDirectories()
        let script = repoRoot.appendingPathComponent("scripts/hearth-daemon-bootstrap.sh")
        guard FileManager.default.isExecutableFile(atPath: script.path) else {
            try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
        }

        try await runProcess(
            executable: "/bin/bash",
            arguments: [script.path, repoRoot.path, paths.appSupportDirectory.path]
        )
    }

    func writeLaunchAgentPlist() throws {
        guard FileManager.default.fileExists(atPath: paths.venvPython.path) else {
            throw DaemonManagerError.bootstrapFailed("venv python missing — run onboarding first")
        }
        try paths.ensureDirectories()
        let stdout = paths.logsDirectory.appendingPathComponent("hearth-daemon.stdout.log").path
        let stderr = paths.logsDirectory.appendingPathComponent("hearth-daemon.stderr.log").path

        let plist: [String: Any] = [
            "Label": paths.launchAgentLabel,
            "ProgramArguments": [
                paths.venvPython.path,
                "-m",
                "hearth_daemon",
            ],
            "WorkingDirectory": paths.appSupportDirectory.path,
            "EnvironmentVariables": [
                "PYTHONUNBUFFERED": "1",
            ],
            "RunAtLoad": true,
            "KeepAlive": true,
            "StandardOutPath": stdout,
            "StandardErrorPath": stderr,
        ]

        let data = try PropertyListSerialization.data(
            fromPropertyList: plist,
            format: .xml,
            options: 0
        )
        try FileManager.default.createDirectory(
            at: paths.launchAgentPlist.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try data.write(to: paths.launchAgentPlist)
    }

    func loadLaunchAgent() throws {
        EnvConfigStore.shared.loadIntoProcessEnvironment()
        try runLaunchctl(arguments: ["load", "-w", paths.launchAgentPlist.path])
    }

    func unloadLaunchAgent() throws {
        try runLaunchctl(arguments: ["unload", "-w", paths.launchAgentPlist.path])
    }

    func isLaunchAgentLoaded() -> Bool {
        let pipe = Pipe()
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        process.arguments = ["list"]
        process.standardOutput = pipe
        do {
            try process.run()
            process.waitUntilExit()
        } catch {
            return false
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        guard let text = String(data: data, encoding: .utf8) else { return false }
        return text.contains(paths.launchAgentLabel)
    }

    func runDoctor() async throws -> String {
        guard FileManager.default.fileExists(atPath: paths.venvPython.path) else {
            throw DaemonManagerError.bootstrapFailed("venv not installed")
        }
        EnvConfigStore.shared.loadIntoProcessEnvironment()
        return try await runProcessCapture(
            executable: paths.venvPython.path,
            arguments: ["-m", "hearth_daemon", "--doctor"],
            environment: processEnvironmentWithEnvFile()
        )
    }

    func readRecentStderrTail(maxBytes: Int = 4000) -> String? {
        let file = paths.logsDirectory.appendingPathComponent("hearth-daemon.stderr.log")
        guard let handle = try? FileHandle(forReadingFrom: file) else { return nil }
        defer { try? handle.close() }
        let size = (try? file.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? 0
        if size == 0 { return nil }
        let offset = max(0, size - maxBytes)
        try? handle.seek(toOffset: UInt64(offset))
        let data = handle.readDataToEndOfFile()
        return String(data: data, encoding: .utf8)
    }

    private func processEnvironmentWithEnvFile() -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        guard let contents = try? String(contentsOf: paths.envFile, encoding: .utf8) else { return env }
        for line in contents.components(separatedBy: .newlines) {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty || trimmed.hasPrefix("#") { continue }
            let parts = trimmed.split(separator: "=", maxSplits: 1).map(String.init)
            guard parts.count == 2 else { continue }
            env[parts[0]] = parts[1]
        }
        return env
    }

    private func runLaunchctl(arguments: [String]) throws {
        let output = try runProcessCaptureSync(
            executable: "/bin/launchctl",
            arguments: arguments
        )
        if output.lowercased().contains("error") {
            throw DaemonManagerError.launchctlFailed(output)
        }
    }

    @discardableResult
    private func runProcessCaptureSync(executable: String, arguments: [String]) throws -> String {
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

    private func runProcess(executable: String, arguments: [String]) async throws {
        _ = try await runProcessCapture(executable: executable, arguments: arguments, environment: nil)
    }

    private func runProcessCapture(
        executable: String,
        arguments: [String],
        environment: [String: String]?
    ) async throws -> String {
        try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let pipe = Pipe()
                let process = Process()
                process.executableURL = URL(fileURLWithPath: executable)
                process.arguments = arguments
                if let environment { process.environment = environment }
                process.standardOutput = pipe
                process.standardError = pipe
                do {
                    try process.run()
                    process.waitUntilExit()
                    let data = pipe.fileHandleForReading.readDataToEndOfFile()
                    let text = String(data: data, encoding: .utf8) ?? ""
                    if process.terminationStatus != 0 {
                        continuation.resume(throwing: DaemonManagerError.bootstrapFailed(text))
                    } else {
                        continuation.resume(returning: text)
                    }
                } catch {
                    continuation.resume(throwing: error)
                }
            }
        }
    }
}