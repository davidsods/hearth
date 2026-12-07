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
    static var launchctlRunner: LaunchctlRunning = SystemLaunchctlRunner.shared

    private let paths = HearthPaths.shared

    func activeEngineConfig() -> HearthEngineConfig {
        HearthEngineConfig.current()
    }

    private func resolvedRepoRoot() -> URL? {
        if let state = InstallState.load(from: paths.appSupportDirectory) {
            return URL(fileURLWithPath: state.repoPath, isDirectory: true)
        }
        return paths.defaultRepoRootFromBundle()
    }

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
        if HearthNbCutoverStore.isEnabled(), activeEngineConfig().kind == .nb {
            try await bootstrapNbEnvironment(repoRoot: repoRoot)
        }
    }

    func bootstrapNbEnvironment(repoRoot: URL) async throws {
        guard HearthNbCutoverStore.isEnabled() else {
            throw DaemonManagerError.bootstrapFailed("hearth-nb bootstrap requires cutover to be enabled")
        }
        let script = repoRoot.appendingPathComponent("scripts/hearth-nb-bootstrap.sh")
        guard FileManager.default.fileExists(atPath: script.path) else {
            throw DaemonManagerError.bootstrapFailed("hearth-nb bootstrap script missing in repo")
        }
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
        let engine = HearthEngineConfig(kind: .legacy)
        let url = engine.daemonLaunchWrapper(appSupport: paths.appSupportDirectory)
        if let existing = try? Data(contentsOf: url), existing == data,
           FileManager.default.isExecutableFile(atPath: url.path) {
            return
        }
        try data.write(to: url)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: url.path)
    }

    private func ensureNbLaunchWrapper() throws {
        try paths.ensureDirectories()
        let engine = HearthEngineConfig(kind: .nb)
        let binDir = paths.appSupportDirectory.appendingPathComponent("bin", isDirectory: true)
        try FileManager.default.createDirectory(at: binDir, withIntermediateDirectories: true)
        let script = """
        #!/bin/bash
        set -euo pipefail
        SUP="$(cd "$(dirname "$0")/.." && pwd)"
        if [[ -f "${SUP}/.env" ]]; then
          set -a
          # shellcheck disable=SC1091
          source "${SUP}/.env"
          set +a
        fi
        unset HEARTH_NB_CUTOVER
        exec "${SUP}/venv-nb/bin/python" -m hearth_nb telegram
        """
        let data = Data(script.utf8)
        let url = engine.daemonLaunchWrapper(appSupport: paths.appSupportDirectory)
        if let existing = try? Data(contentsOf: url), existing == data,
           FileManager.default.isExecutableFile(atPath: url.path) {
            return
        }
        try data.write(to: url)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: url.path)
    }

    private func launchAgentPlistData(engine: HearthEngineConfig) throws -> Data {
        switch engine.kind {
        case .legacy:
            return try legacyLaunchAgentPlistData(engine: engine)
        case .nb:
            return try nbLaunchAgentPlistData(engine: engine)
        }
    }

    private func legacyLaunchAgentPlistData(engine: HearthEngineConfig) throws -> Data {
        guard FileManager.default.fileExists(atPath: engine.venvPython(appSupport: paths.appSupportDirectory).path) else {
            throw DaemonManagerError.bootstrapFailed("venv python missing — run onboarding first")
        }
        try ensureDaemonLaunchWrapper()
        let wrapper = engine.daemonLaunchWrapper(appSupport: paths.appSupportDirectory)
        let stdout = paths.logsDirectory.appendingPathComponent(engine.stdoutLogFileName).path
        let stderr = paths.logsDirectory.appendingPathComponent(engine.stderrLogFileName).path

        let plist: [String: Any] = [
            "Label": engine.launchAgentLabel,
            "ProgramArguments": [wrapper.path],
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

    private func nbLaunchAgentPlistData(engine: HearthEngineConfig) throws -> Data {
        guard FileManager.default.fileExists(atPath: engine.venvPython(appSupport: paths.appSupportDirectory).path) else {
            throw DaemonManagerError.bootstrapFailed("hearth-nb venv missing — run onboarding first")
        }
        try ensureNbLaunchWrapper()
        if let repo = resolvedRepoRoot() {
            let template = repo.appendingPathComponent("scripts/com.hearth.nb.plist.template")
            if FileManager.default.fileExists(atPath: template.path),
               let rendered = try? renderNbLaunchAgentPlist(templateURL: template, engine: engine) {
                return rendered
            }
        }
        let wrapper = engine.daemonLaunchWrapper(appSupport: paths.appSupportDirectory)
        let stdout = paths.logsDirectory.appendingPathComponent(engine.stdoutLogFileName).path
        let stderr = paths.logsDirectory.appendingPathComponent(engine.stderrLogFileName).path
        let plist: [String: Any] = [
            "Label": engine.launchAgentLabel,
            "ProgramArguments": [wrapper.path],
            "AssociatedBundleIdentifiers": [
                Bundle.main.bundleIdentifier ?? "com.hearth.app",
            ],
            "WorkingDirectory": paths.appSupportDirectory.path,
            "EnvironmentVariables": [
                "PYTHONUNBUFFERED": "1",
                "HEARTH_LAUNCH_AGENT_LABEL": engine.launchAgentLabel,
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

    private func renderNbLaunchAgentPlist(templateURL: URL, engine: HearthEngineConfig) throws -> Data {
        let wrapper = engine.daemonLaunchWrapper(appSupport: paths.appSupportDirectory).path
        let text = try String(contentsOf: templateURL, encoding: .utf8)
            .replacingOccurrences(of: "__HEARTH_LAUNCH_WRAPPER__", with: wrapper)
            .replacingOccurrences(of: "__HEARTH_APP_SUPPORT__", with: paths.appSupportDirectory.path)
            .replacingOccurrences(of: "__HEARTH_LOGS_DIR__", with: paths.logsDirectory.path)
        guard let plist = try PropertyListSerialization.propertyList(
            from: Data(text.utf8),
            options: [],
            format: nil
        ) as? [String: Any] else {
            throw DaemonManagerError.bootstrapFailed("Invalid hearth-nb LaunchAgent template")
        }
        return try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
    }

    func writeLaunchAgentPlist() throws {
        let engine = activeEngineConfig()
        let data = try launchAgentPlistData(engine: engine)
        let plistURL = engine.launchAgentPlist()
        try FileManager.default.createDirectory(
            at: plistURL.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        if let existing = try? Data(contentsOf: plistURL), existing == data {
            return
        }
        try data.write(to: plistURL)
    }

    private func launchctlJobRegistered(label: String) -> Bool {
        do {
            _ = try runProcessCaptureSync(
                executable: "/bin/launchctl",
                arguments: ["print", launchAgentServiceName(label: label)]
            )
            return true
        } catch {
            return false
        }
    }

    func unloadLaunchAgent(label: String) throws {
        bootoutLaunchAgentIfLoaded(label: label)
    }

    func unloadPeerEngineIfLoaded() {
        guard HearthNbCutoverStore.isEnabled() else { return }
        let peer = activeEngineConfig().peerLaunchAgentLabel
        bootoutLaunchAgentIfLoaded(label: peer)
    }

    func loadLaunchAgent() throws {
        let engine = activeEngineConfig()
        let python = engine.venvPython(appSupport: paths.appSupportDirectory)
        guard FileManager.default.fileExists(atPath: python.path) else {
            throw DaemonManagerError.bootstrapFailed(
                engine.kind == .nb
                    ? "hearth-nb venv missing — run Install & start first"
                    : "venv python missing — run onboarding first"
            )
        }
        unloadPeerEngineIfLoaded()
        EnvConfigStore.shared.loadIntoProcessEnvironment()
        let plistURL = engine.launchAgentPlist()
        let data = try launchAgentPlistData(engine: engine)
        let prior = try? Data(contentsOf: plistURL)
        if prior != data {
            try FileManager.default.createDirectory(
                at: plistURL.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            try data.write(to: plistURL)
        }
        let wrapperPath = engine.daemonLaunchWrapper(appSupport: paths.appSupportDirectory).path
        if prior == data && launchctlJobRegistered(label: engine.launchAgentLabel) {
            if let loaded = readLaunchAgentProgram(label: engine.launchAgentLabel),
               pathsMatch(loaded, wrapperPath) {
                return
            }
        }
        if launchctlJobRegistered(label: engine.launchAgentLabel) {
            bootoutLaunchAgentIfLoaded(label: engine.launchAgentLabel)
            waitForLaunchAgentGone(label: engine.launchAgentLabel)
        }
        try? bootstrapLaunchAgentWithRetry(plistURL: plistURL, label: engine.launchAgentLabel)
        guard let loaded = readLaunchAgentProgram(label: engine.launchAgentLabel),
              pathsMatch(loaded, wrapperPath) else {
            let seen = readLaunchAgentProgram(label: engine.launchAgentLabel) ?? "(missing)"
            throw DaemonManagerError.launchctlFailed(
                "LaunchAgent program must be \(engine.daemonLaunchWrapperFileName) (saw \(seen))"
            )
        }
    }

    func unloadLaunchAgent() throws {
        let label = activeEngineConfig().launchAgentLabel
        bootoutLaunchAgentIfLoaded(label: label)
    }

    private func readLaunchAgentProgram(label: String? = nil) -> String? {
        let resolved = label ?? activeEngineConfig().launchAgentLabel
        guard let output = try? runProcessCaptureSync(
            executable: "/bin/launchctl",
            arguments: ["print", launchAgentServiceName(label: resolved)]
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

    private func bootoutLaunchAgentIfLoaded(label: String) {
        _ = try? runProcessCaptureSync(
            executable: "/bin/launchctl",
            arguments: ["bootout", launchAgentServiceName(label: label)]
        )
    }

    private func waitForLaunchAgentGone(label: String, timeout: TimeInterval = 10) {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if !launchctlJobRegistered(label: label) { return }
            Thread.sleep(forTimeInterval: 0.2)
        }
    }

    private func bootstrapLaunchAgentWithRetry(plistURL: URL, label: String) throws {
        let backoffs: [TimeInterval] = [1.0, 2.0]
        var lastMsg: String?
        for attempt in 0..<3 {
            do {
                try runLaunchctl(arguments: ["bootstrap", "gui/\(getuid())", plistURL.path])
                _ = label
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
        let engine = activeEngineConfig()
        let python = engine.venvPython(appSupport: paths.appSupportDirectory)
        guard FileManager.default.fileExists(atPath: python.path) else {
            throw DaemonManagerError.bootstrapFailed("venv not installed")
        }
        if engine.kind == .nb {
            return try await runStatus()
        }
        EnvConfigStore.shared.loadIntoProcessEnvironment()
        return try await runProcessCapture(
            executable: python.path,
            arguments: ["-m", "hearth_daemon", "--doctor"],
            environment: processEnvironmentWithEnvFile(),
            workingDirectory: paths.appSupportDirectory
        )
    }

    func runStatus() async throws -> String {
        let engine = activeEngineConfig()
        let python = engine.venvPython(appSupport: paths.appSupportDirectory)
        guard FileManager.default.fileExists(atPath: python.path) else {
            throw DaemonManagerError.bootstrapFailed("venv not installed")
        }
        EnvConfigStore.shared.loadIntoProcessEnvironment()
        var env = processEnvironmentWithEnvFile()
        if engine.kind == .nb {
            env["HEARTH_LAUNCH_AGENT_LABEL"] = engine.launchAgentLabel
        }
        return try await runProcessCapture(
            executable: python.path,
            arguments: engine.statusPythonArguments,
            environment: env,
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
        let stderrFile = paths.logsDirectory.appendingPathComponent(activeEngineConfig().stderrLogFileName)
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
        let file = paths.logsDirectory.appendingPathComponent(activeEngineConfig().stderrLogFileName)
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

    private func launchAgentServiceName(label: String? = nil) -> String {
        let resolved = label ?? activeEngineConfig().launchAgentLabel
        return "gui/\(getuid())/\(resolved)"
    }

    private func readLaunchAgentSnapshot() -> LaunchAgentSnapshot {
        let label = activeEngineConfig().launchAgentLabel
        let output: String
        do {
            output = try runProcessCaptureSync(
                executable: "/bin/launchctl",
                arguments: ["print", launchAgentServiceName(label: label)]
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
        let file = paths.logsDirectory.appendingPathComponent(activeEngineConfig().stderrLogFileName)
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
        let file = paths.logsDirectory.appendingPathComponent(activeEngineConfig().stderrLogFileName)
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
        try DaemonManager.launchctlRunner.capture(executable: executable, arguments: arguments)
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