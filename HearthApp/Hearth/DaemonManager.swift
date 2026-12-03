import Foundation

enum DaemonManagerError: LocalizedError {
    case bootstrapFailed(String)
    case doctorFailed(String)
    case launchctlFailed(String)
    case missingPython
    case daemonUnstable(String)

    var errorDescription: String? {
        switch self {
        case .bootstrapFailed(let msg): return "Daemon bootstrap failed: \(msg)"
        case .doctorFailed(let msg): return "Doctor failed: \(msg)"
        case .launchctlFailed(let msg): return "launchctl error: \(msg)"
        case .missingPython: return "python3 was not found on this Mac."
        case .daemonUnstable(let msg): return msg
        }
    }
}

struct LaunchAgentSnapshot {
    let pid: Int?
    let runs: Int?
    let lastExitStatus: Int?
}

final class DaemonManager {
    static let shared = DaemonManager()
    private let paths = HearthPaths.shared

    func bootstrapEnvironment(repoRoot: URL) async throws {
        try paths.ensureDirectories()
        if OnboardingDetection.bundledLayoutValid(at: repoRoot)
            || paths.bundledDaemonRoot()?.path == repoRoot.path
        {
            let bundleRoot = paths.bundledDaemonRoot() ?? repoRoot
            let script = bundleRoot.appendingPathComponent("scripts/hearth-daemon-bootstrap-bundled.sh")
            if !FileManager.default.isExecutableFile(atPath: script.path) {
                try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
            }
            try await runProcess(
                executable: "/bin/bash",
                arguments: [script.path, bundleRoot.path, paths.appSupportDirectory.path]
            )
            return
        }
        let script = repoRoot.appendingPathComponent("scripts/hearth-daemon-bootstrap.sh")
        if !FileManager.default.isExecutableFile(atPath: script.path) {
            try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
        }

        try await runProcess(
            executable: "/bin/bash",
            arguments: [script.path, repoRoot.path, paths.appSupportDirectory.path]
        )
    }

    /// Stable shell entrypoint so LaunchAgent `ProgramArguments` stays identical across reinstalls
    /// (Background Items / BTM treats a new argv path as a new background item).
    private func ensureDaemonLaunchWrapper() throws {
        try paths.ensureDirectories()
        let binDir = paths.appSupportDirectory.appendingPathComponent("bin", isDirectory: true)
        try FileManager.default.createDirectory(at: binDir, withIntermediateDirectories: true)
        let script = """
        #!/bin/bash
        set -euo pipefail
        SUP="$(cd "$(dirname "$0")/.." && pwd)"
        exec "${SUP}/venv/bin/python" -m hearth_daemon
        """
        let data = Data(script.utf8)
        let url = paths.daemonLaunchWrapper
        if let existing = try? Data(contentsOf: url), existing == data,
           FileManager.default.isExecutableFile(atPath: url.path) {
            return
        }
        try data.write(to: url)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: url.path)
    }

    private func launchAgentPlistData() throws -> Data {
        guard FileManager.default.fileExists(atPath: paths.venvPython.path) else {
            throw DaemonManagerError.bootstrapFailed("venv python missing — run onboarding first")
        }
        try ensureDaemonLaunchWrapper()
        let stdout = paths.logsDirectory.appendingPathComponent("hearth-daemon.stdout.log").path
        let stderr = paths.logsDirectory.appendingPathComponent("hearth-daemon.stderr.log").path

        let plist: [String: Any] = [
            "Label": paths.launchAgentLabel,
            "ProgramArguments": [
                paths.daemonLaunchWrapper.path,
            ],
            "AssociatedBundleIdentifiers": [
                Bundle.main.bundleIdentifier ?? "com.hearth.app",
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

        return try PropertyListSerialization.data(
            fromPropertyList: plist,
            format: .xml,
            options: 0
        )
    }

    func writeLaunchAgentPlist() throws {
        let data = try launchAgentPlistData()
        try FileManager.default.createDirectory(
            at: paths.launchAgentPlist.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        if let existing = try? Data(contentsOf: paths.launchAgentPlist), existing == data {
            return
        }
        try data.write(to: paths.launchAgentPlist)
    }

    private func launchctlJobRegistered() -> Bool {
        do {
            _ = try runProcessCaptureSync(
                executable: "/bin/launchctl",
                arguments: ["print", launchAgentServiceName()]
            )
            return true
        } catch {
            return false
        }
    }

    func loadLaunchAgent() throws {
        EnvConfigStore.shared.loadIntoProcessEnvironment()
        let data = try launchAgentPlistData()
        let prior = try? Data(contentsOf: paths.launchAgentPlist)
        if prior != data {
            try FileManager.default.createDirectory(
                at: paths.launchAgentPlist.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            try data.write(to: paths.launchAgentPlist)
        }
        let wrapperPath = paths.daemonLaunchWrapper.path
        if prior == data && launchctlJobRegistered() {
            if let loaded = readLaunchAgentProgram(),
               pathsMatch(loaded, wrapperPath) {
                return
            }
        }
        if launchctlJobRegistered() {
            bootoutLaunchAgentIfLoaded()
            waitForLaunchAgentGone()
        }
        try? bootstrapLaunchAgentWithRetry()
        guard let loaded = readLaunchAgentProgram(),
              pathsMatch(loaded, wrapperPath) else {
            let seen = readLaunchAgentProgram() ?? "(missing)"
            throw DaemonManagerError.launchctlFailed(
                "LaunchAgent program must be hearth-daemon-launch (saw \(seen))"
            )
        }
    }

    func unloadLaunchAgent() throws {
        bootoutLaunchAgentIfLoaded()
    }

    private func readLaunchAgentProgram() -> String? {
        guard let output = try? runProcessCaptureSync(
            executable: "/bin/launchctl",
            arguments: ["print", launchAgentServiceName()]
        ) else { return nil }
        for line in output.split(separator: "\n") {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.hasPrefix("program = ") {
                return String(trimmed.dropFirst("program = ".count)).trimmingCharacters(in: .whitespaces)
            }
        }
        return nil
    }

    private func pathsMatch(_ loaded: String, _ expected: String) -> Bool {
        let a = URL(fileURLWithPath: loaded).standardizedFileURL
        let b = URL(fileURLWithPath: expected).standardizedFileURL
        return a == b
    }

    private func bootoutLaunchAgentIfLoaded() {
        _ = try? runProcessCaptureSync(
            executable: "/bin/launchctl",
            arguments: ["bootout", launchAgentServiceName()]
        )
    }

    private func waitForLaunchAgentGone(timeout: TimeInterval = 10) {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if !launchctlJobRegistered() { return }
            Thread.sleep(forTimeInterval: 0.2)
        }
    }

    private func bootstrapLaunchAgentWithRetry() throws {
        let backoffs: [TimeInterval] = [1.0, 2.0]
        var lastMsg: String?
        for attempt in 0..<3 {
            do {
                try runLaunchctl(arguments: ["bootstrap", "gui/\(getuid())", paths.launchAgentPlist.path])
                return
            } catch DaemonManagerError.launchctlFailed(let msg) {
                lastMsg = msg
                let lower = msg.lowercased()
                let ioError = lower.contains("bootstrap failed: 5") || lower.contains("input/output error")
                if !ioError || attempt >= 2 {
                    throw DaemonManagerError.launchctlFailed(msg)
                }
                Thread.sleep(forTimeInterval: backoffs[min(attempt, backoffs.count - 1)])
            }
        }
        if let lastMsg {
            throw DaemonManagerError.launchctlFailed(lastMsg)
        }
    }

    /// True only when launchd reports a live PID (not `-` during a KeepAlive crash loop).
    func isDaemonProcessRunning() -> Bool {
        guard let pid = readLaunchAgentSnapshot().pid, pid > 0 else { return false }
        return true
    }

    /// Backward-compatible alias used by status refresh.
    func isLaunchAgentLoaded() -> Bool {
        isDaemonProcessRunning()
    }

    func runDoctor() async throws -> String {
        guard FileManager.default.fileExists(atPath: paths.venvPython.path) else {
            throw DaemonManagerError.bootstrapFailed("venv not installed")
        }
        EnvConfigStore.shared.loadIntoProcessEnvironment()
        return try await runProcessCapture(
            executable: paths.venvPython.path,
            arguments: ["-m", "hearth_daemon", "--doctor"],
            environment: processEnvironmentWithEnvFile(),
            workingDirectory: paths.appSupportDirectory
        )
    }

    func runStatus() async throws -> String {
        guard FileManager.default.fileExists(atPath: paths.venvPython.path) else {
            throw DaemonManagerError.bootstrapFailed("venv not installed")
        }
        EnvConfigStore.shared.loadIntoProcessEnvironment()
        return try await runProcessCapture(
            executable: paths.venvPython.path,
            arguments: ["-m", "hearth_daemon", "--status"],
            environment: processEnvironmentWithEnvFile(),
            workingDirectory: paths.appSupportDirectory
        )
    }

    func launchAgentSnapshot() -> LaunchAgentSnapshot {
        readLaunchAgentSnapshot()
    }

    /// Wait until the LaunchAgent PID stays stable with no new stderr tracebacks.
    func waitForStableDaemon(
        minStableSeconds: TimeInterval = 10,
        timeout: TimeInterval = 30
    ) async throws {
        let stderrFile = paths.logsDirectory.appendingPathComponent("hearth-daemon.stderr.log")
        let baselineSize = fileSize(stderrFile)
        let start = Date()
        var lastPID: Int?
        var stableSince: Date?
        var runsAtStability: Int?

        while Date().timeIntervalSince(start) < timeout {
            let snap = readLaunchAgentSnapshot()
            if let pid = snap.pid, pid > 0 {
                if lastPID == pid {
                    if stableSince == nil { stableSince = Date() }
                    if let since = stableSince, Date().timeIntervalSince(since) >= minStableSeconds {
                        if let runs = snap.runs, runs == runsAtStability {
                            if !stderrHasNewTraceback(sinceOffset: baselineSize) {
                                return
                            }
                        }
                    }
                } else {
                    stableSince = nil
                    runsAtStability = snap.runs
                }
                lastPID = pid
                if stableSince == nil {
                    runsAtStability = snap.runs
                }
            } else {
                lastPID = nil
                stableSince = nil
                runsAtStability = nil
            }
            try await Task.sleep(nanoseconds: 3_000_000_000)
        }
        throw DaemonManagerError.daemonUnstable(compactFailureMessage(sinceStderrOffset: baselineSize))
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

    func humanDaemonFailureMessage() -> String {
        compactFailureMessage(sinceStderrOffset: 0)
    }

    private func launchAgentServiceName() -> String {
        "gui/\(getuid())/\(paths.launchAgentLabel)"
    }

    private func readLaunchAgentSnapshot() -> LaunchAgentSnapshot {
        let output: String
        do {
            output = try runProcessCaptureSync(
                executable: "/bin/launchctl",
                arguments: ["print", launchAgentServiceName()]
            )
        } catch {
            return LaunchAgentSnapshot(pid: nil, runs: nil, lastExitStatus: nil)
        }
        var pid: Int?
        var runs: Int?
        var lastExit: Int?
        for line in output.split(separator: "\n") {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.hasPrefix("pid = ") {
                let raw = trimmed.replacingOccurrences(of: "pid = ", with: "")
                if let value = Int(raw), value > 0 { pid = value }
            } else if trimmed.hasPrefix("runs = ") {
                runs = Int(trimmed.replacingOccurrences(of: "runs = ", with: ""))
            } else if trimmed.hasPrefix("last exit status = ") {
                lastExit = Int(trimmed.replacingOccurrences(of: "last exit status = ", with: ""))
            }
        }
        return LaunchAgentSnapshot(pid: pid, runs: runs, lastExitStatus: lastExit)
    }

    private func fileSize(_ url: URL) -> Int {
        (try? url.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? 0
    }

    private func stderrHasNewTraceback(sinceOffset: Int) -> Bool {
        let file = paths.logsDirectory.appendingPathComponent("hearth-daemon.stderr.log")
        guard let handle = try? FileHandle(forReadingFrom: file) else { return false }
        defer { try? handle.close() }
        let size = fileSize(file)
        guard size > sinceOffset else { return false }
        try? handle.seek(toOffset: UInt64(sinceOffset))
        let data = handle.readDataToEndOfFile()
        guard let text = String(data: data, encoding: .utf8) else { return false }
        return text.contains("Traceback") || text.contains("SettingsError")
    }

    private func compactFailureMessage(sinceStderrOffset: Int) -> String {
        let snap = readLaunchAgentSnapshot()
        var lines: [String] = []
        if let exit = snap.lastExitStatus, exit != 0 {
            lines.append("Daemon last exit status \(exit).")
        } else if snap.pid == nil || snap.pid == 0 {
            lines.append("Daemon is not running (launchd has no live PID).")
        } else {
            lines.append("Daemon did not become stable within the install wait window.")
        }
        if let tail = readStderrTail(sinceOffset: sinceStderrOffset, maxBytes: 1200) {
            let first = tail
                .split(separator: "\n")
                .map { $0.trimmingCharacters(in: .whitespaces) }
                .first { !$0.isEmpty } ?? String(tail.prefix(120))
            lines.append(String(first))
            if tail.count > first.count {
                lines.append(String(tail.suffix(600)))
            }
        }
        return lines.joined(separator: "\n")
    }

    private func readStderrTail(sinceOffset: Int, maxBytes: Int) -> String? {
        let file = paths.logsDirectory.appendingPathComponent("hearth-daemon.stderr.log")
        guard let handle = try? FileHandle(forReadingFrom: file) else { return nil }
        defer { try? handle.close() }
        let size = fileSize(file)
        if size <= sinceOffset { return nil }
        try? handle.seek(toOffset: UInt64(sinceOffset))
        var data = handle.readDataToEndOfFile()
        if data.count > maxBytes {
            data = data.suffix(maxBytes)
        }
        return String(data: data, encoding: .utf8)
    }

    private func processEnvironmentWithEnvFile() -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        guard let contents = try? String(contentsOf: paths.envFile, encoding: .utf8) else { return env }
        for line in contents.components(separatedBy: .newlines) {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty || trimmed.hasPrefix("#") { continue }
            guard let (key, value) = DotenvLine.keyValue(from: trimmed) else { continue }
            env[key] = value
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
        _ = try await runProcessCapture(executable: executable, arguments: arguments, environment: nil, workingDirectory: nil)
    }

    private func runProcessCapture(
        executable: String,
        arguments: [String],
        environment: [String: String]?,
        workingDirectory: URL?
    ) async throws -> String {
        try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let pipe = Pipe()
                let process = Process()
                process.executableURL = URL(fileURLWithPath: executable)
                process.arguments = arguments
                if let environment { process.environment = environment }
                if let workingDirectory { process.currentDirectoryURL = workingDirectory }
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