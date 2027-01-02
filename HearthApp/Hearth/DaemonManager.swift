import CryptoKit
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

enum ConnectionEngineReadiness {
    case stopped
    case legacyRunning
    case waitingForAccessChoices
    case ready(database: String)
}

struct LaunchAgentSnapshot {
    let pid: Int?
    let runs: Int?
    let lastExitStatus: Int?
}

/// Non-reentrant serial queue for load / unload / launch cleanup (waits instead of rejecting).
private actor EngineOperationSerial {
    private var active = false
    private var waiters: [CheckedContinuation<Void, Never>] = []
    fileprivate static var peakConcurrentForTests = 0
    fileprivate static var currentConcurrentForTests = 0

    fileprivate static func resetStatsForTests() {
        peakConcurrentForTests = 0
        currentConcurrentForTests = 0
    }

    private func acquire() async {
        if active {
            await withCheckedContinuation { waiters.append($0) }
        } else {
            active = true
        }
        Self.currentConcurrentForTests += 1
        if Self.currentConcurrentForTests > Self.peakConcurrentForTests {
            Self.peakConcurrentForTests = Self.currentConcurrentForTests
        }
    }

    private func release() {
        Self.currentConcurrentForTests -= 1
        if let next = waiters.first {
            waiters.removeFirst()
            next.resume()
        } else {
            active = false
        }
    }

    fileprivate func perform<T>(_ operation: () async throws -> T) async throws -> T {
        await acquire()
        defer { release() }
        return try await operation()
    }
}

private final class OnceContinuation {
    private let lock = NSLock()
    private var finished = false
    private let continuation: CheckedContinuation<Void, Error>

    init(_ continuation: CheckedContinuation<Void, Error>) {
        self.continuation = continuation
    }

    func complete(with result: Result<Void, Error>) {
        lock.lock()
        defer { lock.unlock() }
        guard !finished else { return }
        finished = true
        switch result {
        case .success:
            continuation.resume()
        case .failure(let error):
            continuation.resume(throwing: error)
        }
    }
}

final class DaemonManager {
    static let shared = DaemonManager()

    private let engineOperations = EngineOperationSerial()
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
    /// Replaces the nb doctor subprocess. Tests point this at a slow script.
    static var nbDoctorProcessOverride: (executable: String, arguments: [String])?
    /// Overrides doctor wait before treating hearth-nb as unhealthy (default 30s).
    static var nbDoctorTimeoutSecondsOverride: TimeInterval?

    private let paths: HearthPaths
    init(paths: HearthPaths = .shared) { self.paths = paths }

    static func resetEngineOperationConcurrencyStatsForTests() {
        EngineOperationSerial.resetStatsForTests()
    }

    static var engineOperationPeakConcurrentForTests: Int {
        EngineOperationSerial.peakConcurrentForTests
    }

    func requireNbHealthyForTests() async throws {
        try await requireNbHealthyBeforeReplacingLegacy()
    }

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

    static func resolveNbRelease(app: URL, support: URL) throws -> (id: String, runtime: URL) {
        let info = NSDictionary(contentsOf: app.appendingPathComponent("Contents/Info.plist"))
        let manifestData = try Data(contentsOf: app.appendingPathComponent("Contents/Resources/hearth-nb/manifest.json"))
        guard let version = info?["CFBundleShortVersionString"] as? String,
              let build = info?["CFBundleVersion"] as? String,
              [version, build].allSatisfy({ $0.range(of: #"^[0-9]+(\.[0-9]+)*$"#, options: .regularExpression) != nil })
        else { throw DaemonManagerError.bootstrapFailed("Invalid bundled hearth-nb release metadata") }
        let sha8 = SHA256.hash(data: manifestData).prefix(4).map { String(format: "%02x", $0) }.joined()
        let release = "\(version)-\(build)-\(sha8)"
        return (release, support.appendingPathComponent("releases/\(release)", isDirectory: true))
    }

    private var nbHost: URL {
        paths.appBundleURL.appendingPathComponent("Contents/Helpers/HearthNBHost.app/Contents/MacOS/HearthNBHost")
    }

    private func nbRelease() throws -> (id: String, runtime: URL)? {
        guard paths.bundledNbRoot() != nil || paths.usesBundledDaemon() || FileManager.default.fileExists(atPath: nbHost.path) else { return nil }
        let support = paths.usesProtectedNbRuntime ? HearthPaths.protectedSupport : paths.appSupportDirectory
        return try Self.resolveNbRelease(app: paths.appBundleURL, support: support)
    }

    func environmentIsInstalled(_ engine: HearthEngineConfig) -> Bool {
        do {
            if engine.kind == .nb, let pin = try nbRelease() {
                return FileManager.default.fileExists(atPath: pin.runtime.appendingPathComponent("release.json").path)
            }
            return FileManager.default.isExecutableFile(atPath: engine.venvPython(appSupport: paths.appSupportDirectory).path)
        } catch { return false }
    }

    private func nbCommand(_ command: String) throws -> (URL, [String]) {
        if let pin = try nbRelease() { return (nbHost, [pin.runtime.path, command]) }
        return (HearthEngineConfig(kind: .nb).venvPython(appSupport: paths.appSupportDirectory), ["-m", "hearth_nb", command])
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
            if paths.usesProtectedNbRuntime {
                guard environmentIsInstalled(HearthEngineConfig(kind: .nb)) else {
                    throw DaemonManagerError.bootstrapFailed("Run install-dev.sh with data protection enabled to install this protected release")
                }
                return
            }
            let script = bundled.appendingPathComponent("scripts/hearth-nb-bootstrap-bundled.sh")
            guard FileManager.default.fileExists(atPath: script.path) else {
                throw DaemonManagerError.bootstrapFailed("bundled hearth-nb bootstrap script missing")
            }
            if !FileManager.default.isExecutableFile(atPath: script.path) {
                try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
            }
            try await runProcess(
                executable: "/bin/bash",
                arguments: [script.path, bundled.path, paths.appSupportDirectory.path,
                            paths.appBundleURL.appendingPathComponent("Contents/Info.plist").path]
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

    private func ensureNbLaunchWrapper(pin: (id: String, runtime: URL)?) throws {
        try paths.ensureDirectories(includeNbData: true)
        let engine = HearthEngineConfig(kind: .nb)
        let binDir = paths.appSupportDirectory.appendingPathComponent("bin", isDirectory: true)
        try FileManager.default.createDirectory(at: binDir, withIntermediateDirectories: true)
        // Keep in sync with scripts/lib/hearth-nb-cutover-env.sh: .env is read as
        // literal KEY=value lines and is never sourced. Shell syntax is rejected.
        // HEARTH_NB_CUTOVER, HEARTH_NB_TEST_DAEMON, HEARTH_ALLOWED_TEST_BOT_IDS,
        // PATH, HOME, proxy and certificate variables, and names starting with
        // _hearth_ or hearth_nb_ are not imported.
        var script = """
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
                  PATH|PYTHONPATH|PYTHONHOME|PYTHONEXECUTABLE|__PYVENV_LAUNCHER__|HOME|LD_LIBRARY_PATH|LD_PRELOAD|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|http_proxy|https_proxy|all_proxy|SSL_CERT_FILE|SSL_CERT_DIR|REQUESTS_CA_BUNDLE|BASH_ENV|PYTHONSTARTUP|HEARTH_NB_CUTOVER|HEARTH_NB_TEST_DAEMON|HEARTH_NB_MAIL_FIXTURE|HEARTH_NB_RESEARCH_FIXTURE|HEARTH_NB_PRODUCTION_TOKEN|HEARTH_LAUNCH_AGENT_LABEL|HEARTH_ALLOWED_TEST_BOT_IDS|HEARTH_RELEASE_ID|HEARTH_RUNTIME_DIR|DYLD_*|LD_*|_hearth_*|hearth_nb_*)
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
        unset HEARTH_NB_MAIL_FIXTURE
        unset HEARTH_NB_RESEARCH_FIXTURE
        unset HEARTH_NB_PRODUCTION_TOKEN __PYVENV_LAUNCHER__
        # Existing data directory. hearth-nb writes under $HEARTH_DATA_DIR/nb.
        export HEARTH_DATA_DIR="${SUP}/data"
        mkdir -p "${HEARTH_DATA_DIR}"
        """
        let launch = pin.map { pin in
            let enableProtection = paths.usesProtectedNbRuntime ? "export HEARTH_NB_KEYCHAIN_DATA_PROTECTION=1\n" : ""
            return enableProtection + "export HEARTH_RELEASE_ID=\(quote(pin.id))\nexec \(quote(nbHost.path)) \(quote(pin.runtime.path))"
        } ?? #"exec "${SUP}/venv-nb/bin/python" -m hearth_nb telegram"#
        script += "\n" + launch + "\n"
        let data = Data(script.utf8)
        let url = engine.daemonLaunchWrapper(appSupport: paths.appSupportDirectory)
        if let existing = try? Data(contentsOf: url), existing == data,
           FileManager.default.isExecutableFile(atPath: url.path) {
            return
        }
        try data.write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: url.path)
    }

    /// App startup: re-pin the saved hearth-nb LaunchAgent after the app moved or upgraded.
    func refreshNbReleasePinAtLaunch() async {
        let nb = HearthEngineConfig(kind: .nb)
        let wrapper = nb.daemonLaunchWrapper(appSupport: paths.appSupportDirectory)
        guard let saved = try? String(contentsOf: wrapper, encoding: .utf8), saved.contains("HearthNBHost"),
              let pin = try? nbRelease() else { return }
        let plistURL = nb.launchAgentPlist(home: Self.launchAgentHome)
        guard let plist = NSDictionary(contentsOf: plistURL), activeEngineConfig().kind == .nb else { return }
        let savedEnv = plist["EnvironmentVariables"] as? [String: String]
        let current = saved.contains("exec \(quote(nbHost.path)) \(quote(pin.runtime.path))")
            && saved.contains("HEARTH_RELEASE_ID=\(quote(pin.id))") && savedEnv?["HEARTH_RELEASE_ID"] == pin.id
        guard !current || !environmentIsInstalled(nb), let bundled = paths.bundledNbRoot() else { return }
        do {
            if !environmentIsInstalled(nb) { try await bootstrapNbEnvironment(repoRoot: bundled) }
            try nbLaunchAgentPlistData(engine: nb).write(to: plistURL, options: .atomic)
        } catch {
            NSLog("Hearth: could not refresh hearth-nb release pin: \(error.localizedDescription)")
        }
    }

    private func quote(_ path: String) -> String { "'" + path.replacingOccurrences(of: "'", with: "'\\''") + "'" }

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
        let pin = try nbRelease()
        guard environmentIsInstalled(engine) else {
            throw DaemonManagerError.bootstrapFailed("hearth-nb venv missing — run onboarding first")
        }
        try ensureNbLaunchWrapper(pin: pin)
        if let template = nbPlistTemplateURL(),
           let rendered = try? renderNbLaunchAgentPlist(templateURL: template, engine: engine, pin: pin) {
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
                "HEARTH_RELEASE_ID": pin?.id ?? "",
                "HEARTH_RUNTIME_DIR": pin?.runtime.path ?? "",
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

    private func renderNbLaunchAgentPlist(templateURL: URL, engine: HearthEngineConfig, pin: (id: String, runtime: URL)?) throws -> Data {
        let wrapper = engine.daemonLaunchWrapper(appSupport: paths.appSupportDirectory).path
        let text = try String(contentsOf: templateURL, encoding: .utf8)
            .replacingOccurrences(of: "__HEARTH_LAUNCH_WRAPPER__", with: wrapper)
            .replacingOccurrences(of: "__HEARTH_APP_SUPPORT__", with: paths.appSupportDirectory.path)
            .replacingOccurrences(of: "__HEARTH_LOGS_DIR__", with: paths.logsDirectory.path)
            .replacingOccurrences(of: "__HEARTH_DATA_DIR__", with: paths.dataDirectory.path)
            .replacingOccurrences(of: "__HEARTH_RELEASE_ID__", with: pin?.id ?? "")
            .replacingOccurrences(of: "__HEARTH_RUNTIME_DIR__", with: pin?.runtime.path ?? "")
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

    private func launchctlJobRegistered(label: String) async -> Bool {
        do {
            _ = try await captureLaunchctl(arguments: ["print", launchAgentServiceName(label: label)])
            return true
        } catch {
            return false
        }
    }

    func unloadLaunchAgent(label: String) async {
        await bootoutLaunchAgentIfLoaded(label: label)
    }

    private func captureLaunchctl(arguments: [String]) async throws -> String {
        try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                do {
                    let text = try Self.launchctlRunner.capture(
                        executable: "/bin/launchctl",
                        arguments: arguments
                    )
                    continuation.resume(returning: text)
                } catch {
                    continuation.resume(throwing: error)
                }
            }
        }
    }

    func launchAgentPlistURL(label: String) -> URL {
        Self.launchAgentHome
            .appendingPathComponent("Library/LaunchAgents", isDirectory: true)
            .appendingPathComponent("\(label).plist")
    }

    /// Stop the job and remove its plist so login cannot load it again.
    func stopAndUnloadLaunchAgent(label: String) async throws {
        let service = launchAgentServiceName(label: label)
        _ = try? await captureLaunchctl(arguments: ["bootout", service])
        _ = try? await captureLaunchctl(arguments: ["disable", service])
        let plist = launchAgentPlistURL(label: label)
        if FileManager.default.fileExists(atPath: plist.path) {
            try FileManager.default.removeItem(at: plist)
        }
        try await ensureLaunchAgentGone(label: label)
    }

    /// Retry bootout and wait until launchd drops the job (mirrors `ensure_job_gone` in shell).
    private func ensureLaunchAgentGone(label: String) async throws {
        for _ in 0..<3 {
            await bootoutLaunchAgentIfLoaded(label: label)
            _ = try? await captureLaunchctl(
                arguments: ["disable", launchAgentServiceName(label: label)]
            )
            try await waitForLaunchAgentGone(label: label)
            if !(await launchctlJobRegistered(label: label)) { return }
        }
        if await launchctlJobRegistered(label: label) {
            throw DaemonManagerError.launchctlFailed(
                "\(label) is still registered after bootout; refusing to continue (would run two engines)"
            )
        }
    }

    /// Stop and unload whichever engine is not `activeLabel`. Refuse to continue if it stays loaded.
    func enforceExclusiveEngine(keeping activeLabel: String) async throws {
        let peer = activeLabel == HearthEngineConfig.nbLaunchAgentLabel
            ? HearthEngineConfig.legacyLaunchAgentLabel
            : HearthEngineConfig.nbLaunchAgentLabel
        try await stopAndUnloadLaunchAgent(label: peer)
        if await launchctlJobRegistered(label: peer) {
            throw DaemonManagerError.launchctlFailed(
                "refusing to start \(activeLabel) while \(peer) is still loaded"
            )
        }
    }

    /// Cutover off, or a switch back to the legacy daemon: com.hearth.nb must not keep running.
    func rollbackToLegacyEngine() async throws {
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let plistExists = FileManager.default.fileExists(atPath: launchAgentPlistURL(label: label).path)
        let loaded = await launchctlJobRegistered(label: label)
        if !plistExists && !loaded {
            return
        }
        try await stopAndUnloadLaunchAgent(label: label)
        if await launchctlJobRegistered(label: label) {
            throw DaemonManagerError.launchctlFailed("rollback left \(label) loaded")
        }
    }

    func rollbackNbEngineIfCutoverOff() async throws {
        guard !cutoverEnabled() else { return }
        try await rollbackToLegacyEngine()
    }

    func unloadPeerEngineIfLoaded() async throws {
        try await stopAndUnloadLaunchAgent(label: activeEngineConfig().peerLaunchAgentLabel)
    }

    /// After a start, exactly one of the two engine jobs may be loaded.
    func verifyOnlyOneEngineLoaded(expectedLabel: String) async throws {
        let labels = [
            HearthEngineConfig.legacyLaunchAgentLabel,
            HearthEngineConfig.nbLaunchAgentLabel,
        ]
        func loadedLabels() async -> [String] {
            var seen: [String] = []
            for label in labels where await launchctlJobRegistered(label: label) {
                seen.append(label)
            }
            return seen
        }
        if await loadedLabels() != [expectedLabel] {
            for label in labels where label != expectedLabel {
                try await stopAndUnloadLaunchAgent(label: label)
            }
        }
        let loaded = await loadedLabels()
        if loaded != [expectedLabel] {
            let seen = loaded.isEmpty ? "none" : loaded.joined(separator: ", ")
            throw DaemonManagerError.launchctlFailed(
                "expected only \(expectedLabel) to be loaded (saw \(seen))"
            )
        }
    }

    /// Doctor must pass before com.hearth.daemon is stopped. Output is discarded.
    private func requireNbHealthyBeforeReplacingLegacy() async throws {
        let (python, arguments) = try nbCommand("doctor")
        guard FileManager.default.isExecutableFile(atPath: python.path) else {
            throw DaemonManagerError.doctorFailed(
                "hearth-nb health check failed; leaving com.hearth.daemon in place"
            )
        }
        let env = environmentForNbStatus()
        let workDir = paths.appSupportDirectory
        let timeout = Self.nbDoctorTimeoutSecondsOverride ?? 30
        let doctorFailed = DaemonManagerError.doctorFailed(
            "hearth-nb health check failed; leaving com.hearth.daemon in place"
        )
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            let gate = OnceContinuation(continuation)
            let process = Process()
            if let override = Self.nbDoctorProcessOverride {
                process.executableURL = URL(fileURLWithPath: override.executable)
                process.arguments = override.arguments
            } else {
                process.executableURL = python
                process.arguments = arguments
            }
            process.environment = env
            process.currentDirectoryURL = workDir
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.nullDevice
            process.terminationHandler = { proc in
                if proc.terminationStatus != 0 {
                    gate.complete(with: .failure(doctorFailed))
                } else {
                    gate.complete(with: .success(()))
                }
            }
            Task {
                try? await Task.sleep(nanoseconds: UInt64(timeout * 1_000_000_000))
                if process.isRunning {
                    process.terminate()
                }
                gate.complete(with: .failure(doctorFailed))
            }
            do {
                try process.run()
            } catch {
                gate.complete(with: .failure(doctorFailed))
            }
        }
    }

    private func legacyLaunchAgentBackup() -> Data? {
        let plist = launchAgentPlistURL(label: HearthEngineConfig.legacyLaunchAgentLabel)
        return try? Data(contentsOf: plist)
    }

    /// Put com.hearth.daemon back after hearth-nb failed to stay up.
    private func restoreLegacyDaemon(from backup: Data?) async throws {
        let nbLabel = HearthEngineConfig.nbLaunchAgentLabel
        try await stopAndUnloadLaunchAgent(label: nbLabel)
        if await launchctlJobRegistered(label: nbLabel) {
            throw DaemonManagerError.launchctlFailed(
                "\(nbLabel) is still registered after bootout; refusing to restore com.hearth.daemon (would run two engines)"
            )
        }
        guard let backup else {
            try await reloadLegacyDaemonIfPresent()
            return
        }
        let label = HearthEngineConfig.legacyLaunchAgentLabel
        if await launchctlJobRegistered(label: label),
           await isLiveProcessRunning(label: label) {
            return
        }
        let plist = launchAgentPlistURL(label: label)
        try FileManager.default.createDirectory(
            at: plist.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try backup.write(to: plist)
        await enableLaunchAgent(label: label)
        if await launchctlJobRegistered(label: label),
           await isLiveProcessRunning(label: label) {
            return
        }
        do {
            try await bootstrapLaunchAgentWithRetry(plistURL: plist, label: label)
        } catch {
            if await launchctlJobRegistered(label: label),
               await isLiveProcessRunning(label: label) {
                return
            }
            throw error
        }
        try await waitForStableProcess(label: label)
    }

    func restoreLegacyDaemonForTests(from backup: Data?) async throws {
        try await restoreLegacyDaemon(from: backup)
    }

    func reloadLegacyDaemonIfPresentForTests() async throws {
        try await reloadLegacyDaemonIfPresent()
    }

    private func reloadLegacyDaemonIfPresent() async throws {
        let label = HearthEngineConfig.legacyLaunchAgentLabel
        let plist = launchAgentPlistURL(label: label)
        guard FileManager.default.fileExists(atPath: plist.path) else { return }
        if await launchctlJobRegistered(label: label),
           await isLiveProcessRunning(label: label) {
            return
        }
        if await launchctlJobRegistered(label: label) {
            let service = launchAgentServiceName(label: label)
            _ = try? await captureLaunchctl(arguments: ["kickstart", "-k", service])
            try await Task.sleep(nanoseconds: 500_000_000)
            if await isLiveProcessRunning(label: label) {
                return
            }
        }
        await enableLaunchAgent(label: label)
        try await bootstrapLaunchAgentWithRetry(plistURL: plist, label: label)
    }

    func loadLaunchAgent() async throws {
        try await engineOperations.perform {
            try await self.loadLaunchAgentBody(engine: self.activeEngineConfig())
        }
    }

    func startConnectionsEngine() async throws {
        try await engineOperations.perform {
            let engine = activeEngineConfig()
            guard engine.kind == .nb else {
                throw DaemonManagerError.bootstrapFailed("Hearth’s Connections engine is not selected")
            }
            if await isLiveProcessRunning(label: engine.launchAgentLabel) { return }
            try await loadLaunchAgentBody(engine: engine)
        }
    }

    private func loadLaunchAgentBody(engine: HearthEngineConfig) async throws {
        if engine.kind == .nb, let bundled = paths.bundledNbRoot(), !environmentIsInstalled(engine) {
            try await bootstrapNbEnvironment(repoRoot: bundled)
        }
        guard environmentIsInstalled(engine) else {
            throw DaemonManagerError.bootstrapFailed(
                engine.kind == .nb
                    ? "hearth-nb venv missing — run Install & start first"
                    : "venv python missing — run onboarding first"
            )
        }
        if engine.kind == .nb {
            try await requireNbHealthyBeforeReplacingLegacy()
        }
        let legacyBackup = engine.kind == .nb ? legacyLaunchAgentBackup() : nil
        do {
            if engine.kind == .legacy || !cutoverEnabled() {
                try await rollbackToLegacyEngine()
            }
            if engine.kind == .legacy {
                try await enforceExclusiveEngine(keeping: engine.launchAgentLabel)
            }
            await enableLaunchAgent(label: engine.launchAgentLabel)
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
            let plistUnchanged = prior == data
            let alreadyRegistered = await launchctlJobRegistered(label: engine.launchAgentLabel)
            if plistUnchanged && alreadyRegistered {
                if let loaded = await readLaunchAgentProgram(label: engine.launchAgentLabel),
                   pathsMatch(loaded, wrapperPath),
                   await isLiveProcessRunning(label: engine.launchAgentLabel) {
                    if engine.kind == .nb {
                        try await stopAndUnloadLaunchAgent(label: HearthEngineConfig.legacyLaunchAgentLabel)
                    }
                    try await verifyOnlyOneEngineLoaded(expectedLabel: engine.launchAgentLabel)
                    return
                }
            }
            if await launchctlJobRegistered(label: engine.launchAgentLabel) {
                await bootoutLaunchAgentIfLoaded(label: engine.launchAgentLabel)
                try await waitForLaunchAgentGone(label: engine.launchAgentLabel)
            }
            try await bootstrapLaunchAgentWithRetry(plistURL: plistURL, label: engine.launchAgentLabel)
            guard let loaded = await readLaunchAgentProgram(label: engine.launchAgentLabel),
                  pathsMatch(loaded, wrapperPath) else {
                let seen = await readLaunchAgentProgram(label: engine.launchAgentLabel) ?? "(missing)"
                throw DaemonManagerError.launchctlFailed(
                    "LaunchAgent program must be \(engine.daemonLaunchWrapperFileName) (saw \(seen))"
                )
            }
            if engine.kind == .nb {
                try await stopAndUnloadLaunchAgent(label: HearthEngineConfig.legacyLaunchAgentLabel)
                try await waitForStableProcess(label: engine.launchAgentLabel)
            } else {
                try await enforceExclusiveEngine(keeping: engine.launchAgentLabel)
            }
            try await verifyOnlyOneEngineLoaded(expectedLabel: engine.launchAgentLabel)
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
    func stopEnginesThatDoNotMatchSelection() async throws {
        let engine = activeEngineConfig()
        if engine.kind == .nb {
            let nbLabel = HearthEngineConfig.nbLaunchAgentLabel
            let nbLoaded = await launchctlJobRegistered(label: nbLabel)
            var healthy = false
            do {
                try await requireNbHealthyBeforeReplacingLegacy()
                healthy = true
            } catch {
                healthy = false
            }
            if !healthy {
                if nbLoaded {
                    try await rollbackToLegacyEngine()
                }
                try await reloadLegacyDaemonIfPresent()
                return
            }
            let nbLive = await isLiveProcessRunning(label: nbLabel)
            if !nbLoaded || !nbLive {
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
            let loaded = await launchctlJobRegistered(label: label)
            if !plistExists && !loaded {
                continue
            }
            try await stopAndUnloadLaunchAgent(label: label)
            if await launchctlJobRegistered(label: label) {
                throw DaemonManagerError.launchctlFailed(
                    "left \(label) loaded; selection is \(selected)"
                )
            }
        }
    }

    func unloadLaunchAgent() async throws {
        try await engineOperations.perform {
            await self.bootoutLaunchAgentIfLoaded(label: self.activeEngineConfig().launchAgentLabel)
            try await self.stopEnginesThatDoNotMatchSelection()
        }
    }

    /// Launch cleanup without blocking the main actor. Failures are surfaced on the main actor.
    func stopUnselectedEnginesAtLaunch(surfaceError: @escaping @MainActor (String) -> Void) {
        Task.detached {
            do {
                try await self.engineOperations.perform {
                    await self.refreshNbReleasePinAtLaunch()
                    try await self.stopEnginesThatDoNotMatchSelection()
                }
            } catch {
                let message = error.localizedDescription
                await surfaceError(message)
            }
        }
    }

    private func readLaunchAgentProgram(label: String? = nil) async -> String? {
        let resolved = label ?? activeEngineConfig().launchAgentLabel
        guard let output = try? await captureLaunchctl(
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

    private func bootoutLaunchAgentIfLoaded(label: String) async {
        _ = try? await captureLaunchctl(
            arguments: ["bootout", launchAgentServiceName(label: label)]
        )
    }

    private func enableLaunchAgent(label: String) async {
        _ = try? await captureLaunchctl(
            arguments: ["enable", launchAgentServiceName(label: label)]
        )
    }

    private func waitForLaunchAgentGone(label: String, timeout: TimeInterval? = nil) async throws {
        let limit = timeout ?? Self.launchAgentGoneTimeout
        let deadline = Date().addingTimeInterval(limit)
        while Date() < deadline {
            if !(await launchctlJobRegistered(label: label)) { return }
            try await Task.sleep(nanoseconds: 200_000_000)
        }
        if await launchctlJobRegistered(label: label) {
            throw DaemonManagerError.launchctlFailed(
                "\(label) is still registered after bootout (waited \(limit)s)"
            )
        }
    }

    private func bootstrapLaunchAgentWithRetry(plistURL: URL, label: String) async throws {
        let backoffs: [TimeInterval] = [1.0, 2.0]
        var lastMsg: String?
        for attempt in 0..<3 {
            do {
                try await runLaunchctl(arguments: ["bootstrap", "gui/\(getuid())", plistURL.path])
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
    func isDaemonProcessRunning() async -> Bool {
        await isLiveProcessRunning(label: activeEngineConfig().launchAgentLabel)
    }

    private func isLiveProcessRunning(label: String) async -> Bool {
        guard let pid = await readLaunchAgentSnapshot(label: label).pid, pid > 0 else { return false }
        return kill(pid_t(pid), 0) == 0
    }

    func waitForStableProcessForTests(label: String) async throws {
        let minStable = Self.stableProcessMinSecondsOverride ?? 6
        try await waitForStableProcess(label: label, minStableSeconds: minStable)
    }

    func isLiveProcessRunningForTests(label: String) async -> Bool {
        await isLiveProcessRunning(label: label)
    }

    private func waitForStableProcess(label: String, minStableSeconds: TimeInterval = 6) async throws {
        let deadline = Date().addingTimeInterval(30)
        var lastPID: Int?
        var lastRuns: Int?
        var stableSince: Date?
        while Date() < deadline {
            let snap = await readLaunchAgentSnapshot(label: label)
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
    func isLaunchAgentLoaded() async -> Bool {
        await isDaemonProcessRunning()
    }

    func runDoctor() async throws -> String {
        let engine = activeEngineConfig()
        if environmentIsInstalled(HearthEngineConfig(kind: .nb)) {
            let (nbPython, arguments) = try nbCommand("doctor")
            _ = try await runProcessCapture(
                executable: nbPython.path,
                arguments: arguments,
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
            let (python, args) = engine.kind == .nb
                ? try nbCommand("status")
                : (engine.venvPython(appSupport: paths.appSupportDirectory), engine.statusPythonArguments)
            guard FileManager.default.fileExists(atPath: python.path) else {
                throw DaemonManagerError.bootstrapFailed("venv not installed")
            }
            executable = python.path
            arguments = args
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

    func launchAgentSnapshot() async -> LaunchAgentSnapshot {
        await readLaunchAgentSnapshot(label: activeEngineConfig().launchAgentLabel)
    }

    func connectionScopeDatabase() async -> String? {
        guard activeEngineConfig().kind == .nb, let pid = await launchAgentSnapshot().pid else { return nil }
        return connectionScopeDatabase(for: pid)
    }

    func connectionEngineReadiness() async -> ConnectionEngineReadiness {
        let engine = activeEngineConfig()
        guard let pid = await readLaunchAgentSnapshot(label: engine.launchAgentLabel).pid,
              let process = pid_t(exactly: pid), process > 0, kill(process, 0) == 0 else {
            if engine.kind == .nb, await isLiveProcessRunning(label: engine.peerLaunchAgentLabel) {
                return .legacyRunning
            }
            return .stopped
        }
        guard engine.kind == .nb else { return .legacyRunning }
        guard let database = connectionScopeDatabase(for: pid) else { return .waitingForAccessChoices }
        return .ready(database: database)
    }

    private func connectionScopeDatabase(for pid: Int) -> String? {
        let marker = paths.dataDirectory.appendingPathComponent("connection-scopes-runtime.json")
        guard let data = try? Data(contentsOf: marker), let state = try? JSONDecoder().decode([String].self, from: data), state.count == 2, state[0] == String(pid) else { return nil }
        return state[1]
    }

    func browserIsInstalled() async throws -> Bool {
        let line = try await runNbPython([
            "-c", "import playwright; from hearth_nb.browser.install import chromium_installed; print(int(chromium_installed()))",
        ], offline: true)
        if line == Data("1".utf8) { return true }
        if line == Data("0".utf8) { return false }
        throw URLError(.cannotDecodeContentData)
    }

    func installBrowser() async throws {
        _ = try await runNbPython(["-m", "hearth_nb", "browser", "install"], offline: false)
    }

    struct PageFetchEntry: Decodable {
        let timestamp: Date
        let host, reason: String
    }

    /// Reads the configured engine log without starting the engine or exposing helper errors.
    func pageFetchHistory() async -> [PageFetchEntry]? {
        let key = "HEARTH_EGRESS_LOG"
        let config = EnvConfigStore.statusEnvironment(
            base: ProcessInfo.processInfo.environment, file: paths.envFile
        ) { $0 == key }
        guard let log = config[key] else { return nil }
        do {
            let result = try await runNbPython([
                "-c", "import json; from hearth_nb.egress_logger import read_page_fetch_history; print(json.dumps(read_page_fetch_history()))",
            ], offline: true, settings: [key: log])
            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .secondsSince1970
            return try decoder.decode([PageFetchEntry]?.self, from: result)
        } catch { return nil }
    }

    private func runNbPython(_ arguments: [String], offline: Bool, settings: [String: String] = [:]) async throws -> Data {
        let python: URL
        // The release packager stages both packages in this interpreter's
        // site-packages before signing. These helpers need no daemon release.
        if let bundle = paths.bundledNbRoot() {
            #if arch(arm64)
            python = bundle.appendingPathComponent("python-arm64/bin/python3")
            #else
            python = bundle.appendingPathComponent("python-x86_64/bin/python3")
            #endif
        } else {
            python = HearthEngineConfig(kind: .nb).venvPython(appSupport: paths.appSupportDirectory)
        }
        var environment = [
            "HOME": FileManager.default.homeDirectoryForCurrentUser.path,
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            // chromium_installed() and the installer spawn Python again for Playwright.
            "PYTHONSAFEPATH": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        ]
        environment["PLAYWRIGHT_BROWSERS_PATH"] = ProcessInfo.processInfo.environment["PLAYWRIGHT_BROWSERS_PATH"]
        let invocation = ["-I", "-B"] + arguments
        let profile = "(version 1) (allow default) (deny network*)"
        return try await MacChecks.output(
            executable: offline ? URL(fileURLWithPath: "/usr/bin/sandbox-exec") : python,
            arguments: offline ? ["-p", profile, python.path] + invocation : invocation,
            environment: environment.merging(settings) { existing, _ in existing },
            directory: paths.appSupportDirectory, input: Data())
    }

    func clearLocalIndex(confirmedDatabase: String) async throws -> String {
        guard let database = await connectionScopeDatabase(), database.hasPrefix("/"),
              database == database.trimmingCharacters(in: .whitespacesAndNewlines),
              database == confirmedDatabase else {
            throw DaemonManagerError.bootstrapFailed("The connection scopes runtime changed.")
        }
        let (executable, arguments) = try nbCommand("index-clear")
        var environment = [
            "HEARTH_NB_CONNECTION_SCOPES": "1",
            "HEARTH_NB_OS_EGRESS_ENFORCE": "1",
            "HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE": "1",
            "HEARTH_DATA_DIR": paths.dataDirectory.path,
            "HEARTH_HEARTH_DB": database,
            // Pin the confirmed canonical database; Python refuses a symlink or a changed resolution.
            "HEARTH_NB_INDEX_CLEAR_DATABASE": database,
            "PYTHONSAFEPATH": "1",
            "PYTHONNOUSERSITE": "1",
        ]
        environment["HEARTH_RELEASE_ID"] = try nbRelease()?.id
        // The helper needs only local files. If sandbox setup fails, it never starts.
        let profile = "(version 1) (allow default) (deny network*)"
        return try await runProcessCapture(executable: "/usr/bin/sandbox-exec",
                                           arguments: ["-p", profile, executable.path] + arguments,
                                           environment: environment, workingDirectory: paths.appSupportDirectory)
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var macChecksEnabled: Bool {
        guard MacWorkspace.enabled else { return false }
        let setting = macCheckSettings["HEARTH_NB_MAC_CHECKS_ENABLED"]?
            .trimmingCharacters(in: .whitespacesAndNewlines).lowercased() ?? ""
        return setting.isEmpty || ["1", "true", "yes", "on"].contains(setting)
    }

    /// Only the settings the check needs, on top of the health check's allowlist. No secrets.
    var macCheckSettings: [String: String] {
        let keys: Set = ["HEARTH_NB_MAC_CHECKS_ENABLED", "HEARTH_NB_CONNECTION_SCOPES", "HEARTH_HEARTH_DB",
                         "HEARTH_USER_TIMEZONE", Self.dayOneIdeasFlag]
        return environmentByReadingEnvFile(base: ProcessInfo.processInfo.environment, file: paths.envFile).filter { keys.contains($0.key) }
    }

    private static let dayOneIdeasFlag = "HEARTH_NB_DAY_ONE_IDEAS_ENABLED"

    var macDayOneIdeasEnabled: Bool {
        let setting = macCheckSettings[Self.dayOneIdeasFlag]?
            .trimmingCharacters(in: .whitespacesAndNewlines).lowercased() ?? ""
        return ["1", "true", "yes", "on"].contains(setting)
    }

    struct MacDayOneIdea: Decodable {
        let text, draft: String
    }

    func macDayOneIdeas() async throws -> [MacDayOneIdea] {
        struct Reply: Decodable { let ideas: [MacDayOneIdea] }
        let line = try await macHelper("mac-check", input: JSONEncoder().encode(["action": "day_one_ideas"]))
        return try JSONDecoder().decode(Reply.self, from: line).ideas
    }

    struct MacCheckReply: Decodable {
        enum Outcome: String, Decodable { case changed, unchanged }
        struct Starter: Decodable {
            let suggestion, calendarID, summary: String
            enum CodingKeys: String, CodingKey { case suggestion, calendarID = "calendar_id", summary }
        }
        let reply: String
        let outcome: Outcome?
        let starter: Starter?
    }

    func macStarter(_ payload: [String: String]) async throws -> MacCheckReply {
        let line = try await macHelper("mac-check", input: JSONEncoder().encode(payload))
        return try JSONDecoder().decode(MacCheckReply.self, from: line)
    }

    func macCheck(_ payload: [String: String]) async throws -> String {
        // The helper talks to the local model only.
        var input = payload
        if payload["phase"] == "classify" {
            // Use a separate wire action so older engines cannot execute a classification as "say".
            input["action"] = "classify"
        }
        let action = input["action"] ?? ""
        let network = action == "submit" ? "" : "(allow network-outbound (remote ip \"localhost:*\"))"
        let line = try await macHelper("mac-check", network: network, input: JSONEncoder().encode(input))
        let result = try JSONDecoder().decode(MacCheckReply.self, from: line)
        // The shared runtime carries text for chat and the full acknowledgement for card actions.
        if MacChecks.Action(rawValue: action) != nil {
            return String(decoding: line, as: UTF8.self)
        }
        return result.reply
    }

    /// The Debug panel's read-only report. No network at all.
    func macDebug() async throws -> Data { try await macHelper("mac-debug") }

    private func macHelper(_ command: String, network: String = "", input: Data = Data()) async throws -> Data {
        let (executable, arguments) = try nbCommand(command)
        let environment = environmentForNbStatus().merging(macCheckSettings) { _, setting in setting }.merging([
            "HEARTH_NB_OS_EGRESS_ENFORCE": "1", "HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE": "1",
            "PYTHONSAFEPATH": "1", "PYTHONNOUSERSITE": "1",
        ]) { _, required in required }
        // If sandbox setup fails, the helper never starts.
        let profile = "(version 1) (allow default) (deny network*) " + network
        return try await MacChecks.output(
            executable: URL(fileURLWithPath: "/usr/bin/sandbox-exec"), arguments: ["-p", profile, executable.path] + arguments,
            environment: environment, directory: paths.appSupportDirectory, input: input)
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
            let snap = await readLaunchAgentSnapshot(label: label)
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
        throw DaemonManagerError.daemonUnstable(await compactFailureMessage(sinceStderrOffset: baselineSize))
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

    func humanDaemonFailureMessage() async -> String {
        await compactFailureMessage(sinceStderrOffset: 0)
    }

    private func launchAgentServiceName(label: String? = nil) -> String {
        let resolved = label ?? activeEngineConfig().launchAgentLabel
        return "gui/\(getuid())/\(resolved)"
    }

    private func readLaunchAgentSnapshot(label: String) async -> LaunchAgentSnapshot {
        let output: String
        do {
            output = try await captureLaunchctl(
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

    private func compactFailureMessage(sinceStderrOffset: Int) async -> String {
        let snap = await readLaunchAgentSnapshot(label: activeEngineConfig().launchAgentLabel)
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
    /// Mirrors `hearth_nb_dotenv_key_allowed_for_doctor` in `hearth-nb-cutover-env.sh`.
    static func dotenvKeyAllowedForNbDoctor(_ key: String) -> Bool {
        if dotenvKeyLooksSecret(key) { return false }
        switch key {
        case "HEARTH_DATA_DIR",
             "HEARTH_OLLAMA_BASE_URL", "HEARTH_OLLAMA_MODEL", "HEARTH_OLLAMA_NUM_CTX",
             "HEARTH_INSTALL_RAM_GB", "HEARTH_OLLAMA_KEEP_ALIVE", "HEARTH_OLLAMA_PRELOAD_ON_STARTUP",
             "HEARTH_OLLAMA_REASONING_EFFORT", "HEARTH_INTENT_ROUTER",
             "HEARTH_TRACING", "HEARTH_TRACING_MAX_TURNS", "HEARTH_TRACING_MAX_MB",
             "HEARTH_DOCUMENT_MAX_BYTES", "HEARTH_DOCUMENT_MAX_PAGES",
             "HEARTH_DOCUMENT_MAX_STORED_CHARS", "HEARTH_DOCUMENT_EXTRACT_TIMEOUT_SEC",
             "HEARTH_NB_DOCUMENT_QA_ENABLED", "HEARTH_NB_DOC_FOLLOWUP_ENABLED",
             "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS", "HEARTH_TELEGRAM_ALLOW_UNRESTRICTED":
            return true
        default:
            return false
        }
    }

    private static func dotenvKeyLooksSecret(_ key: String) -> Bool {
        key.hasSuffix("_TOKEN_FILE")
            || key.hasSuffix("_TOKEN")
            || key.hasSuffix("_KEY")
            || key.hasSuffix("_SECRET")
    }

    func environmentForNbStatus(
        processEnvironment: [String: String]? = nil,
        envFile: URL? = nil
    ) -> [String: String] {
        var env = processEnvironment ?? ProcessInfo.processInfo.environment
        let denied: Set<String> = [
            "PATH",
            "HOME",
            "PYTHONPATH",
            "PYTHONHOME",
            "__PYVENV_LAUNCHER__",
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
            "HEARTH_NB_MAIL_FIXTURE",
            "HEARTH_NB_RESEARCH_FIXTURE",
            "HEARTH_NB_CUTOVER",
            "HEARTH_NB_PRODUCTION_TOKEN",
            "HEARTH_LAUNCH_AGENT_LABEL",
            "HEARTH_ALLOWED_TEST_BOT_IDS",
        ]
        for key in Array(env.keys) {
            if denied.contains(key)
                || Self.dotenvKeyLooksSecret(key)
                || key.hasPrefix("DYLD_")
                || key.hasPrefix("LD_")
                || key.hasPrefix("_hearth_")
                || key.hasPrefix("hearth_nb_") {
                env.removeValue(forKey: key)
            }
        }
        // allowListedDotenv: status reads only dotenv keys allowed for the nb doctor.
        env = EnvConfigStore.statusEnvironment(
            base: env, file: envFile ?? paths.envFile, allowsDotenvKey: Self.dotenvKeyAllowedForNbDoctor
        )
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        if let dir = getpwuid(getuid())?.pointee.pw_dir {
            env["HOME"] = String(cString: dir)
        }
        if cutoverEnabled(), activeEngineConfig().kind == .nb {
            env["HEARTH_LAUNCH_AGENT_LABEL"] = HearthEngineConfig.nbLaunchAgentLabel
        }
        // Existing data directory. hearth-nb appends /nb, so this must not already end in nb.
        env["HEARTH_DATA_DIR"] = paths.dataDirectory.path
        env["HEARTH_RELEASE_ID"] = (try? nbRelease())?.id
        if paths.usesProtectedNbRuntime { env["HEARTH_NB_KEYCHAIN_DATA_PROTECTION"] = "1" }
        return env
    }

    private func processEnvironmentWithEnvFile() -> [String: String] {
        environmentByReadingEnvFile(
            base: ProcessInfo.processInfo.environment,
            file: paths.envFile
        )
    }

    func environmentByReadingEnvFile(base: [String: String], file: URL) -> [String: String] {
        EnvConfigStore.statusEnvironment(base: base, file: file)
    }

    private func runLaunchctl(arguments: [String]) async throws {
        let output = try await captureLaunchctl(arguments: arguments)
        if output.lowercased().contains("error") {
            throw DaemonManagerError.launchctlFailed(output)
        }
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
