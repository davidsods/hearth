import Darwin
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

    private let engineSwitchLock = NSLock()
    private var engineSwitchInProgress = false
    static var launchctlRunner: LaunchctlRunning = SystemLaunchctlRunner.shared
    /// Preferences for engine + cutover. Tests inject a suite; the app uses standard.
    static var preferences: UserDefaults = .standard
    /// Home used when unloading LaunchAgent plists. Tests point this at a temp directory.
    static var launchAgentHome: URL = FileManager.default.homeDirectoryForCurrentUser
    /// How long to wait for launchd to drop a job. Tests set this to 0.
    static var launchAgentGoneTimeout: TimeInterval = 10
    /// Replaces the status executable. Tests point this at a script. Nil in the app.
    static var statusProcessOverride: (executable: String, arguments: [String])?
    /// Overrides stable-PID wait duration. Tests set this to a small value.
    static var stableProcessMinSecondsOverride: TimeInterval?

    private let paths = HearthPaths.shared

    func activeEngineConfig() -> HearthEngineConfig {
        HearthEngineConfig.current(defaults: Self.preferences)
    }

    private func cutoverEnabled() -> Bool {
        HearthNbCutoverStore.isEnabled(defaults: Self.preferences)
    }

    private func resolvedRepoRoot() -> URL? {
        if let state = InstallState.load(from: paths.appSupportDirectory) {
            return URL(fileURLWithPath: state.repoPath, isDirectory: true)
        }
        return paths.defaultRepoRootFromBundle()
    }

    func bootstrapEnvironment(repoRoot: URL) async throws {
        try paths.ensureDirectoriesForCurrentEngine()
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
        } else {
            let script = repoRoot.appendingPathComponent("scripts/hearth-daemon-bootstrap.sh")
            if !FileManager.default.isExecutableFile(atPath: script.path) {
                try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
            }
            try await runProcess(
                executable: "/bin/bash",
                arguments: [script.path, repoRoot.path, paths.appSupportDirectory.path]
            )
        }
        // Packaged hearth-nb stays off unless the engine setting selects it.
        if cutoverEnabled(), activeEngineConfig().kind == .nb {
            try await bootstrapNbEnvironment(repoRoot: repoRoot)
        }
    }

    func bootstrapNbEnvironment(repoRoot: URL) async throws {
        try paths.ensureDirectories(includeNbData: true)
        guard cutoverEnabled() else {
            throw DaemonManagerError.bootstrapFailed("hearth-nb bootstrap requires cutover to be enabled")
        }
        if let bundled = paths.bundledNbRoot() {
            let script = bundled.appendingPathComponent("scripts/hearth-nb-bootstrap-bundled.sh")
            guard FileManager.default.fileExists(atPath: script.path) else {
                throw DaemonManagerError.bootstrapFailed("bundled hearth-nb bootstrap script missing")
            }
            if !FileManager.default.isExecutableFile(atPath: script.path) {
                try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
            }
            try await runProcess(
                executable: "/bin/bash",
                arguments: [script.path, bundled.path, paths.appSupportDirectory.path]
            )
            return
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
        try paths.ensureDirectoriesForCurrentEngine()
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
        try paths.ensureDirectories(includeNbData: true)
        let engine = HearthEngineConfig(kind: .nb)
        let binDir = paths.appSupportDirectory.appendingPathComponent("bin", isDirectory: true)
        try FileManager.default.createDirectory(at: binDir, withIntermediateDirectories: true)
        // Keep in sync with scripts/lib/hearth-nb-cutover-env.sh: .env is read as
        // literal KEY=value lines and is never sourced. Shell syntax is rejected.
        // HEARTH_NB_CUTOVER, HEARTH_NB_TEST_DAEMON, HEARTH_ALLOWED_TEST_BOT_IDS,
        // PATH, HOME, proxy and certificate variables, and names starting with
        // _hearth_ or hearth_nb_ are not imported.
        let script = """
        #!/bin/bash
        set -euo pipefail
        SUP="$(cd "$(dirname "$0")/.." && pwd)"
        if [[ -f "${SUP}/.env" ]]; then
          # Literal KEY=value only. Do not source: a value like $(...) would run.
          _hearth_dotenv_ok=1
          _hearth_pass=0
          while [[ "${_hearth_pass}" -lt 2 ]]; do
            while IFS= read -r _hearth_line || [[ -n "${_hearth_line}" ]]; do
              _hearth_line="${_hearth_line%$'\\r'}"
              _hearth_line="${_hearth_line#"${_hearth_line%%[![:space:]]*}"}"
              [[ -z "${_hearth_line}" ]] && continue
              case "${_hearth_line}" in
                "#"*) continue ;;
              esac
              if [[ "${_hearth_line}" == export[[:space:]]* ]]; then
                _hearth_line="${_hearth_line#export}"
                _hearth_line="${_hearth_line#"${_hearth_line%%[![:space:]]*}"}"
              fi
              case "${_hearth_line}" in
                *=*) ;;
                *) _hearth_dotenv_ok=0 ;;
              esac
              [[ "${_hearth_dotenv_ok}" -eq 1 ]] || break
              _hearth_key="${_hearth_line%%=*}"
              _hearth_value="${_hearth_line#*=}"
              case "${_hearth_key}" in
                [A-Za-z_][A-Za-z0-9_]*) ;;
                *) _hearth_dotenv_ok=0 ;;
              esac
              case "${_hearth_key}" in
                *[!A-Za-z0-9_]*) _hearth_dotenv_ok=0 ;;
              esac
              [[ "${_hearth_dotenv_ok}" -eq 1 ]] || break
              if printf '%s' "${_hearth_value}" | /usr/bin/grep -q '[$`\\\\;&|<>()]'; then
                _hearth_dotenv_ok=0
                break
              fi
              if [[ "${_hearth_pass}" -eq 1 ]]; then
                case "${_hearth_key}" in
                  PATH|PYTHONPATH|PYTHONHOME|PYTHONEXECUTABLE|HOME|LD_LIBRARY_PATH|LD_PRELOAD|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|http_proxy|https_proxy|all_proxy|SSL_CERT_FILE|SSL_CERT_DIR|REQUESTS_CA_BUNDLE|BASH_ENV|PYTHONSTARTUP|HEARTH_NB_CUTOVER|HEARTH_NB_TEST_DAEMON|HEARTH_NB_PRODUCTION_TOKEN|HEARTH_LAUNCH_AGENT_LABEL|HEARTH_ALLOWED_TEST_BOT_IDS|DYLD_*|LD_*|_hearth_*|hearth_nb_*)
                    continue
                    ;;
                  *[!A-Za-z0-9_]*|[0-9]*)
                    continue
                    ;;
                esac
                export "${_hearth_key}=${_hearth_value}"
              fi
            done < "${SUP}/.env"
            [[ "${_hearth_dotenv_ok}" -eq 1 ]] || break
            _hearth_pass=$((_hearth_pass + 1))
          done
          if [[ "${_hearth_dotenv_ok}" -ne 1 ]]; then
            echo "error: refusing Application Support .env because a line is not a literal KEY=value." >&2
            exit 1
          fi
        fi
        unset HEARTH_NB_CUTOVER
        unset HEARTH_NB_TEST_DAEMON
        unset HEARTH_NB_PRODUCTION_TOKEN
        # Existing data directory. hearth-nb writes under $HEARTH_DATA_DIR/nb.
        export HEARTH_DATA_DIR="${SUP}/data"
        mkdir -p "${HEARTH_DATA_DIR}"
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
        if let template = nbPlistTemplateURL(),
           let rendered = try? renderNbLaunchAgentPlist(templateURL: template, engine: engine) {
            return rendered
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
                "HEARTH_DATA_DIR": paths.dataDirectory.path,
            ],
            "RunAtLoad": true,
            // Restart only after a non-zero exit. A missing token exits 0.
            "KeepAlive": [
                "SuccessfulExit": false,
            ],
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
            .replacingOccurrences(of: "__HEARTH_DATA_DIR__", with: paths.dataDirectory.path)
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

    func launchAgentPlistURL(label: String) -> URL {
        Self.launchAgentHome
            .appendingPathComponent("Library/LaunchAgents", isDirectory: true)
            .appendingPathComponent("\(label).plist")
    }

    /// Stop the job and remove its plist so login cannot load it again.
    func stopAndUnloadLaunchAgent(label: String) throws {
        let service = launchAgentServiceName(label: label)
        _ = try? runProcessCaptureSync(
            executable: "/bin/launchctl",
            arguments: ["bootout", service]
        )
        _ = try? runProcessCaptureSync(
            executable: "/bin/launchctl",
            arguments: ["disable", service]
        )
        let plist = launchAgentPlistURL(label: label)
        if FileManager.default.fileExists(atPath: plist.path) {
            try FileManager.default.removeItem(at: plist)
        }
        try ensureLaunchAgentGone(label: label)
    }

    /// Retry bootout and wait until launchd drops the job (mirrors `ensure_job_gone` in shell).
    private func ensureLaunchAgentGone(label: String) throws {
        for _ in 0..<3 {
            bootoutLaunchAgentIfLoaded(label: label)
            _ = try? runProcessCaptureSync(
                executable: "/bin/launchctl",
                arguments: ["disable", launchAgentServiceName(label: label)]
            )
            try waitForLaunchAgentGoneOrThrow(label: label)
            if !launchctlJobRegistered(label: label) { return }
        }
        if launchctlJobRegistered(label: label) {
            throw DaemonManagerError.launchctlFailed(
                "\(label) is still registered after bootout; refusing to continue (would run two engines)"
            )
        }
    }

    /// Stop and unload whichever engine is not `activeLabel`. Refuse to continue if it stays loaded.
    func enforceExclusiveEngine(keeping activeLabel: String) throws {
        let peer = activeLabel == HearthEngineConfig.nbLaunchAgentLabel
            ? HearthEngineConfig.legacyLaunchAgentLabel
            : HearthEngineConfig.nbLaunchAgentLabel
        try stopAndUnloadLaunchAgent(label: peer)
        if launchctlJobRegistered(label: peer) {
            throw DaemonManagerError.launchctlFailed(
                "refusing to start \(activeLabel) while \(peer) is still loaded"
            )
        }
    }

    /// Cutover off, or a switch back to the legacy daemon: com.hearth.nb must not keep running.
    func rollbackToLegacyEngine() throws {
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let plistExists = FileManager.default.fileExists(atPath: launchAgentPlistURL(label: label).path)
        let loaded = launchctlJobRegistered(label: label)
        if !plistExists && !loaded {
            return
        }
        try stopAndUnloadLaunchAgent(label: label)
        if launchctlJobRegistered(label: label) {
            throw DaemonManagerError.launchctlFailed("rollback left \(label) loaded")
        }
    }

    func rollbackNbEngineIfCutoverOff() throws {
        guard !cutoverEnabled() else { return }
        try rollbackToLegacyEngine()
    }

    func unloadPeerEngineIfLoaded() throws {
        try stopAndUnloadLaunchAgent(label: activeEngineConfig().peerLaunchAgentLabel)
    }

    /// After a start, exactly one of the two engine jobs may be loaded.
    func verifyOnlyOneEngineLoaded(expectedLabel: String) throws {
        let labels = [
            HearthEngineConfig.legacyLaunchAgentLabel,
            HearthEngineConfig.nbLaunchAgentLabel,
        ]
        func loadedLabels() -> [String] {
            labels.filter { launchctlJobRegistered(label: $0) }
        }
        if loadedLabels() != [expectedLabel] {
            for label in labels where label != expectedLabel {
                try stopAndUnloadLaunchAgent(label: label)
            }
        }
        let loaded = loadedLabels()
        if loaded != [expectedLabel] {
            let seen = loaded.isEmpty ? "none" : loaded.joined(separator: ", ")
            throw DaemonManagerError.launchctlFailed(
                "expected only \(expectedLabel) to be loaded (saw \(seen))"
            )
        }
    }

    /// Doctor must pass before com.hearth.daemon is stopped. Output is discarded.
    private func requireNbHealthyBeforeReplacingLegacy() throws {
        let python = HearthEngineConfig(kind: .nb).venvPython(appSupport: paths.appSupportDirectory)
        guard FileManager.default.isExecutableFile(atPath: python.path) else {
            throw DaemonManagerError.doctorFailed(
                "hearth-nb health check failed; leaving com.hearth.daemon in place"
            )
        }
        let process = Process()
        process.executableURL = python
        process.arguments = ["-m", "hearth_nb", "doctor"]
        process.environment = environmentForNbStatus()
        process.currentDirectoryURL = paths.appSupportDirectory
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
        } catch {
            throw DaemonManagerError.doctorFailed(
                "hearth-nb health check failed; leaving com.hearth.daemon in place"
            )
        }
        process.waitUntilExit()
        if process.terminationStatus != 0 {
            throw DaemonManagerError.doctorFailed(
                "hearth-nb health check failed; leaving com.hearth.daemon in place"
            )
        }
    }

    private func legacyLaunchAgentBackup() -> Data? {
        let plist = launchAgentPlistURL(label: HearthEngineConfig.legacyLaunchAgentLabel)
        return try? Data(contentsOf: plist)
    }

    /// Put com.hearth.daemon back after hearth-nb failed to stay up.
    private func restoreLegacyDaemon(from backup: Data?) async throws {
        let nbLabel = HearthEngineConfig.nbLaunchAgentLabel
        try stopAndUnloadLaunchAgent(label: nbLabel)
        if launchctlJobRegistered(label: nbLabel) {
            throw DaemonManagerError.launchctlFailed(
                "\(nbLabel) is still registered after bootout; refusing to restore com.hearth.daemon (would run two engines)"
            )
        }
        guard let backup else {
            try reloadLegacyDaemonIfPresent()
            return
        }
        let label = HearthEngineConfig.legacyLaunchAgentLabel
        let plist = launchAgentPlistURL(label: label)
        try FileManager.default.createDirectory(
            at: plist.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try backup.write(to: plist)
        enableLaunchAgent(label: label)
        try await bootstrapLaunchAgentWithRetry(plistURL: plist, label: label)
        try await waitForStableProcess(label: label)
    }

    func restoreLegacyDaemonForTests(from backup: Data?) async throws {
        try await restoreLegacyDaemon(from: backup)
    }

    private func reloadLegacyDaemonIfPresent() throws {
        let label = HearthEngineConfig.legacyLaunchAgentLabel
        let plist = launchAgentPlistURL(label: label)
        guard FileManager.default.fileExists(atPath: plist.path) else { return }
        if launchctlJobRegistered(label: label) { return }
        enableLaunchAgent(label: label)
        try bootstrapLaunchAgentWithRetry(plistURL: plist, label: label)
    }

    func loadLaunchAgent() async throws {
        engineSwitchLock.lock()
        if engineSwitchInProgress {
            engineSwitchLock.unlock()
            throw DaemonManagerError.launchctlFailed("engine switch already in progress")
        }
        engineSwitchInProgress = true
        engineSwitchLock.unlock()
        defer {
            engineSwitchLock.lock()
            engineSwitchInProgress = false
            engineSwitchLock.unlock()
        }

        let engine = activeEngineConfig()
        let python = engine.venvPython(appSupport: paths.appSupportDirectory)
        guard FileManager.default.fileExists(atPath: python.path) else {
            throw DaemonManagerError.bootstrapFailed(
                engine.kind == .nb
                    ? "hearth-nb venv missing — run Install & start first"
                    : "venv python missing — run onboarding first"
            )
        }
        if engine.kind == .nb {
            try requireNbHealthyBeforeReplacingLegacy()
        }
        let legacyBackup = engine.kind == .nb ? legacyLaunchAgentBackup() : nil
        do {
            if engine.kind == .legacy || !cutoverEnabled() {
                try rollbackToLegacyEngine()
            }
            if engine.kind == .legacy {
                try enforceExclusiveEngine(keeping: engine.launchAgentLabel)
            }
            enableLaunchAgent(label: engine.launchAgentLabel)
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
                   pathsMatch(loaded, wrapperPath),
                   isLiveProcessRunning(label: engine.launchAgentLabel) {
                    if engine.kind == .nb {
                        try stopAndUnloadLaunchAgent(label: HearthEngineConfig.legacyLaunchAgentLabel)
                    }
                    try verifyOnlyOneEngineLoaded(expectedLabel: engine.launchAgentLabel)
                    return
                }
            }
            if launchctlJobRegistered(label: engine.launchAgentLabel) {
                bootoutLaunchAgentIfLoaded(label: engine.launchAgentLabel)
                try await waitForLaunchAgentGone(label: engine.launchAgentLabel)
            }
            try await bootstrapLaunchAgentWithRetry(plistURL: plistURL, label: engine.launchAgentLabel)
            guard let loaded = readLaunchAgentProgram(label: engine.launchAgentLabel),
                  pathsMatch(loaded, wrapperPath) else {
                let seen = readLaunchAgentProgram(label: engine.launchAgentLabel) ?? "(missing)"
                throw DaemonManagerError.launchctlFailed(
                    "LaunchAgent program must be \(engine.daemonLaunchWrapperFileName) (saw \(seen))"
                )
            }
            if engine.kind == .nb {
                try await waitForStableProcess(label: engine.launchAgentLabel)
                try stopAndUnloadLaunchAgent(label: HearthEngineConfig.legacyLaunchAgentLabel)
            } else {
                try enforceExclusiveEngine(keeping: engine.launchAgentLabel)
            }
            try verifyOnlyOneEngineLoaded(expectedLabel: engine.launchAgentLabel)
        } catch {
            if engine.kind == .nb {
                var restoreFailed: Error?
                let backoffs: [TimeInterval] = [0.5, 1.0, 2.0]
                for attempt in 0..<3 {
                    do {
                        try await restoreLegacyDaemon(from: legacyBackup)
                        restoreFailed = nil
                        break
                    } catch let restoreError {
                        restoreFailed = restoreError
                        if attempt < 2 {
                            try await Task.sleep(nanoseconds: UInt64(backoffs[attempt] * 1_000_000_000))
                        }
                    }
                }
                if let restoreFailed {
                    throw DaemonManagerError.bootstrapFailed(
                        "\(error.localizedDescription); could not restore com.hearth.daemon after \(restoreFailed.localizedDescription)"
                    )
                }
            }
            throw error
        }
    }

    /// Boot out every engine whose label is not the current selection.
    /// The classic daemon stays loaded until hearth-nb is up and its doctor passes.
    func stopEnginesThatDoNotMatchSelection() throws {
        let engine = activeEngineConfig()
        if engine.kind == .nb {
            let nbLabel = HearthEngineConfig.nbLaunchAgentLabel
            let nbLoaded = launchctlJobRegistered(label: nbLabel)
            var healthy = false
            do {
                try requireNbHealthyBeforeReplacingLegacy()
                healthy = true
            } catch {
                healthy = false
            }
            if !healthy {
                if nbLoaded {
                    try rollbackToLegacyEngine()
                }
                try reloadLegacyDaemonIfPresent()
                return
            }
            if !nbLoaded || !isLiveProcessRunning(label: nbLabel) {
                return
            }
        }
        let selected = engine.launchAgentLabel
        let labels = [
            HearthEngineConfig.legacyLaunchAgentLabel,
            HearthEngineConfig.nbLaunchAgentLabel,
        ]
        for label in labels where label != selected {
            let plistExists = FileManager.default.fileExists(atPath: launchAgentPlistURL(label: label).path)
            let loaded = launchctlJobRegistered(label: label)
            if !plistExists && !loaded {
                continue
            }
            try stopAndUnloadLaunchAgent(label: label)
            if launchctlJobRegistered(label: label) {
                throw DaemonManagerError.launchctlFailed(
                    "left \(label) loaded; selection is \(selected)"
                )
            }
        }
    }

    func unloadLaunchAgent() throws {
        // Boot out the selected engine first. Peer cleanup can throw, and that
        // must not leave the engine the user asked to stop still running.
        bootoutLaunchAgentIfLoaded(label: activeEngineConfig().launchAgentLabel)
        try stopEnginesThatDoNotMatchSelection()
    }

    /// Launch cleanup. launchd work stays off the main thread. Failures are surfaced.
    func stopUnselectedEnginesAtLaunch(surfaceError: @escaping (String) -> Void) {
        DispatchQueue.global(qos: .utility).async {
            do {
                try self.stopEnginesThatDoNotMatchSelection()
            } catch {
                let message = error.localizedDescription
                DispatchQueue.main.async {
                    surfaceError(message)
                }
            }
        }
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

    private func enableLaunchAgent(label: String) {
        _ = try? runProcessCaptureSync(
            executable: "/bin/launchctl",
            arguments: ["enable", launchAgentServiceName(label: label)]
        )
    }

    private func waitForLaunchAgentGoneOrThrow(label: String, timeout: TimeInterval? = nil) throws {
        let limit = timeout ?? Self.launchAgentGoneTimeout
        let deadline = Date().addingTimeInterval(limit)
        while Date() < deadline {
            if !launchctlJobRegistered(label: label) { return }
            Thread.sleep(forTimeInterval: 0.2)
        }
        if launchctlJobRegistered(label: label) {
            throw DaemonManagerError.launchctlFailed(
                "\(label) is still registered after bootout (waited \(limit)s)"
            )
        }
    }

    private func waitForLaunchAgentGone(label: String, timeout: TimeInterval? = nil) async throws {
        let limit = timeout ?? Self.launchAgentGoneTimeout
        let deadline = Date().addingTimeInterval(limit)
        while Date() < deadline {
            if !launchctlJobRegistered(label: label) { return }
            try await Task.sleep(nanoseconds: 200_000_000)
        }
        if launchctlJobRegistered(label: label) {
            throw DaemonManagerError.launchctlFailed(
                "\(label) is still registered after bootout (waited \(limit)s)"
            )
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

    private func bootstrapLaunchAgentWithRetry(plistURL: URL, label: String) async throws {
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
                try await Task.sleep(
                    nanoseconds: UInt64(backoffs[min(attempt, backoffs.count - 1)] * 1_000_000_000)
                )
            }
        }
        if let lastMsg {
            throw DaemonManagerError.launchctlFailed(lastMsg)
        }
    }

    /// True only when launchd reports a live PID the kernel still has (not `-` after exit 0).
    func isDaemonProcessRunning() -> Bool {
        isLiveProcessRunning(label: activeEngineConfig().launchAgentLabel)
    }

    private func isLiveProcessRunning(label: String) -> Bool {
        guard let pid = readLaunchAgentSnapshot(label: label).pid, pid > 0 else { return false }
        return kill(pid_t(pid), 0) == 0
    }

    func waitForStableProcessForTests(label: String) async throws {
        let minStable = Self.stableProcessMinSecondsOverride ?? 6
        try await waitForStableProcess(label: label, minStableSeconds: minStable)
    }

    func isLiveProcessRunningForTests(label: String) -> Bool {
        isLiveProcessRunning(label: label)
    }

    private func waitForStableProcess(label: String, minStableSeconds: TimeInterval = 6) async throws {
        let deadline = Date().addingTimeInterval(30)
        var lastPID: Int?
        var lastRuns: Int?
        var stableSince: Date?
        while Date() < deadline {
            let snap = readLaunchAgentSnapshot(label: label)
            guard let pid = snap.pid, pid > 0, kill(pid_t(pid), 0) == 0 else {
                lastPID = nil
                lastRuns = nil
                stableSince = nil
                try await Task.sleep(nanoseconds: 300_000_000)
                continue
            }
            if lastPID == pid, snap.runs == lastRuns {
                if stableSince == nil {
                    stableSince = Date()
                } else if Date().timeIntervalSince(stableSince!) >= minStableSeconds {
                    return
                }
            } else {
                stableSince = Date()
            }
            lastPID = pid
            lastRuns = snap.runs
            try await Task.sleep(nanoseconds: 300_000_000)
        }
        throw DaemonManagerError.daemonUnstable(
            "LaunchAgent \(label) did not reach a stable live PID"
        )
    }

    /// Backward-compatible alias used by status refresh.
    func isLaunchAgentLoaded() -> Bool {
        isDaemonProcessRunning()
    }

    func runDoctor() async throws -> String {
        let engine = activeEngineConfig()
        let nbPython = HearthEngineConfig(kind: .nb).venvPython(appSupport: paths.appSupportDirectory)
        if FileManager.default.fileExists(atPath: nbPython.path) {
            _ = try await runProcessCapture(
                executable: nbPython.path,
                arguments: ["-m", "hearth_nb", "doctor"],
                environment: environmentForNbStatus(),
                workingDirectory: paths.appSupportDirectory
            )
            if engine.kind == .nb {
                return try await runStatus()
            }
        } else if engine.kind == .nb {
            throw DaemonManagerError.doctorFailed("venv-nb Python is missing")
        }
        let python = engine.venvPython(appSupport: paths.appSupportDirectory)
        guard FileManager.default.fileExists(atPath: python.path) else {
            throw DaemonManagerError.bootstrapFailed("venv not installed")
        }
        EnvConfigStore.shared.loadIntoProcessEnvironment()
        return try await runProcessCapture(
            executable: python.path,
            arguments: ["-m", "hearth_daemon", "--doctor"],
            environment: processEnvironmentWithEnvFile(),
            workingDirectory: paths.appSupportDirectory
        )
    }

    private func nbPlistTemplateURL() -> URL? {
        if let bundled = paths.bundledNbRoot() {
            let template = bundled.appendingPathComponent("scripts/com.hearth.nb.plist.template")
            if FileManager.default.fileExists(atPath: template.path) {
                return template
            }
        }
        if let repo = resolvedRepoRoot() {
            let template = repo.appendingPathComponent("scripts/com.hearth.nb.plist.template")
            if FileManager.default.fileExists(atPath: template.path) {
                return template
            }
        }
        return nil
    }

    func runStatus() async throws -> String {
        let engine = activeEngineConfig()
        let executable: String
        let arguments: [String]
        if let override = Self.statusProcessOverride {
            executable = override.executable
            arguments = override.arguments
        } else {
            let python = engine.venvPython(appSupport: paths.appSupportDirectory)
            guard FileManager.default.fileExists(atPath: python.path) else {
                throw DaemonManagerError.bootstrapFailed("venv not installed")
            }
            executable = python.path
            arguments = engine.statusPythonArguments
        }
        let env: [String: String]
        if engine.kind == .nb {
            env = environmentForNbStatus()
        } else if Self.statusProcessOverride == nil {
            EnvConfigStore.shared.loadIntoProcessEnvironment()
            env = processEnvironmentWithEnvFile()
        } else {
            env = ProcessInfo.processInfo.environment
        }
        return try await runProcessCapture(
            executable: executable,
            arguments: arguments,
            environment: env,
            workingDirectory: Self.statusProcessOverride == nil ? paths.appSupportDirectory : nil,
            returnStatusJSONOnFailure: true
        )
    }

    func launchAgentSnapshot() -> LaunchAgentSnapshot {
        readLaunchAgentSnapshot(label: activeEngineConfig().launchAgentLabel)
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

        let label = activeEngineConfig().launchAgentLabel
        while Date().timeIntervalSince(start) < timeout {
            let snap = readLaunchAgentSnapshot(label: label)
            if let pid = snap.pid, pid > 0, kill(pid_t(pid), 0) == 0 {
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

    private func readLaunchAgentSnapshot(label: String) -> LaunchAgentSnapshot {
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
        let snap = readLaunchAgentSnapshot(label: activeEngineConfig().launchAgentLabel)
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

    /// Env for `hearth_nb status` and nb doctor. Drops .env overrides that can
    /// retarget Python, the account home, or the production-token decision.
    /// When cutover is on and hearth-nb is selected, the child checks that
    /// engine's identity (`com.hearth.nb`), not a label planted in `.env`.
    func environmentForNbStatus(
        processEnvironment: [String: String]? = nil,
        envFile: URL? = nil
    ) -> [String: String] {
        var env = environmentByReadingEnvFile(
            base: processEnvironment ?? ProcessInfo.processInfo.environment,
            file: envFile ?? paths.envFile
        )
        let denied: Set<String> = [
            "PATH",
            "HOME",
            "PYTHONPATH",
            "PYTHONHOME",
            "PYTHONEXECUTABLE",
            "LD_LIBRARY_PATH",
            "LD_PRELOAD",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "REQUESTS_CA_BUNDLE",
            "BASH_ENV",
            "PYTHONSTARTUP",
            "HEARTH_NB_TEST_DAEMON",
            "HEARTH_NB_CUTOVER",
            "HEARTH_NB_PRODUCTION_TOKEN",
            "HEARTH_LAUNCH_AGENT_LABEL",
            "HEARTH_ALLOWED_TEST_BOT_IDS",
        ]
        for key in Array(env.keys) {
            if denied.contains(key)
                || key.hasPrefix("DYLD_")
                || key.hasPrefix("LD_")
                || key.hasPrefix("_hearth_")
                || key.hasPrefix("hearth_nb_") {
                env.removeValue(forKey: key)
            }
        }
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        if let dir = getpwuid(getuid())?.pointee.pw_dir {
            env["HOME"] = String(cString: dir)
        }
        if cutoverEnabled(), activeEngineConfig().kind == .nb {
            env["HEARTH_LAUNCH_AGENT_LABEL"] = HearthEngineConfig.nbLaunchAgentLabel
        }
        // Existing data directory. hearth-nb appends /nb, so this must not already end in nb.
        env["HEARTH_DATA_DIR"] = paths.dataDirectory.path
        return env
    }

    private func processEnvironmentWithEnvFile() -> [String: String] {
        environmentByReadingEnvFile(
            base: ProcessInfo.processInfo.environment,
            file: paths.envFile
        )
    }

    private func environmentByReadingEnvFile(base: [String: String], file: URL) -> [String: String] {
        var env = base
        guard let contents = try? String(contentsOf: file, encoding: .utf8) else { return env }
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
        workingDirectory: URL?,
        returnStatusJSONOnFailure: Bool = false
    ) async throws -> String {
        try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let stdoutPipe = Pipe()
                let stderrPipe = Pipe()
                let combined = Pipe()
                let process = Process()
                process.executableURL = URL(fileURLWithPath: executable)
                process.arguments = arguments
                if let environment { process.environment = environment }
                if let workingDirectory { process.currentDirectoryURL = workingDirectory }
                if returnStatusJSONOnFailure {
                    process.standardOutput = stdoutPipe
                    process.standardError = stderrPipe
                } else {
                    process.standardOutput = combined
                    process.standardError = combined
                }
                do {
                    try process.run()
                    process.waitUntilExit()
                    if returnStatusJSONOnFailure {
                        let stdout =
                            String(data: stdoutPipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
                        let stderr =
                            String(data: stderrPipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
                        if process.terminationStatus != 0 {
                            if let data = stdout.data(using: .utf8),
                               HearthStatusSnapshot.parse(jsonData: data) != nil {
                                continuation.resume(returning: stdout)
                                return
                            }
                            let detail = stdout.isEmpty ? stderr : stdout
                            continuation.resume(throwing: DaemonManagerError.bootstrapFailed(detail))
                        } else {
                            continuation.resume(returning: stdout)
                        }
                        return
                    }
                    let text =
                        String(data: combined.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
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