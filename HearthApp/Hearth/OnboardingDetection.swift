import Foundation

struct OnboardingDetectionResult: Equatable {
    var repoReady: Bool
    var ollamaReachable: Bool
    var modelReady: Bool
    var telegramReady: Bool
    var venvReady: Bool
    var daemonHealthy: Bool
    var envFileReady: Bool

    var prerequisitesMet: Bool {
        repoReady && ollamaReachable && modelReady && telegramReady
    }

    /// Daemon running with venv — onboarding can complete without another install.
    var readyToFinish: Bool {
        prerequisitesMet && venvReady && daemonHealthy && envFileReady
    }

    var needsInstallBootstrap: Bool {
        prerequisitesMet && !readyToFinish
    }
}

enum OnboardingDetection {
    static func repoLayoutValid(at url: URL) -> Bool {
        let daemonSrc = url.appendingPathComponent("src/hearth_daemon", isDirectory: true)
        return FileManager.default.fileExists(atPath: daemonSrc.path)
    }

    static func bundledLayoutValid(at url: URL) -> Bool {
        let manifest = url.appendingPathComponent("manifest.json")
        let wheels = url.appendingPathComponent("wheels", isDirectory: true)
        return FileManager.default.fileExists(atPath: manifest.path)
            && FileManager.default.fileExists(atPath: wheels.path)
    }

    static func daemonLayoutValid(at url: URL) -> Bool {
        repoLayoutValid(at: url) || bundledLayoutValid(at: url)
    }

    static func evaluate(config: OnboardingStore) async -> OnboardingDetectionResult {
        let paths = HearthPaths.shared
        let repoOK = daemonLayoutValid(at: config.repoRootURL)
        let reachable = await OllamaService.isReachable()
        let modelOK = reachable ? await isConfiguredModelAvailable(config) : false
        // Typed settings count. They are saved by the install step this enables.
        let telegramOK = config.telegramProblem == nil
        let venvOK = DaemonManager.shared.environmentIsInstalled(HearthEngineConfig.current())
        let daemonUp = await DaemonManager.shared.isDaemonProcessRunning()
        let statusModel = EnvConfigStore.statusModel(at: paths, environment: ProcessInfo.processInfo.environment)
        let modelMatchesStatus = statusModel == nil || statusModel == EnvConfigStore.normalizedModel(config.ollamaModel)
        let envOK = FileManager.default.fileExists(atPath: paths.envFile.path)
            && envHasTelegramToken()
        return OnboardingDetectionResult(
            repoReady: repoOK,
            ollamaReachable: reachable,
            modelReady: modelOK,
            telegramReady: telegramOK,
            venvReady: venvOK,
            daemonHealthy: daemonUp && modelMatchesStatus,
            envFileReady: envOK
        )
    }

    static func isConfiguredModelAvailable(
        _ config: OnboardingStore, check: (String) async -> Bool = { await OllamaService.isModelAvailable($0) }
    ) async -> Bool {
        guard let model = EnvConfigStore.normalizedModel(config.ollamaModel) else { return false }
        return await check(model)
    }

    private static func envHasTelegramToken() -> Bool {
        TelegramTokenStore.isConfigured()
    }

    static func applyInstallState(
        _ config: inout OnboardingStore, paths: HearthPaths = .shared,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        qwenEnabled: Bool = MacPreflightService.qwenEnabled
    ) {
        if let model = MacPreflightService.preferredOnboardingModel(
            at: paths, environment: environment, qwenEnabled: qwenEnabled
        ) {
            config.ollamaModel = model
        }
        guard let state = InstallState.load(from: paths.appSupportDirectory) else { return }
        if OnboardingDetection.daemonLayoutValid(at: URL(fileURLWithPath: state.repoPath, isDirectory: true)) {
            config.repoRootURL = URL(fileURLWithPath: state.repoPath, isDirectory: true)
        } else if let bundled = paths.bundledDaemonRoot() {
            config.repoRootURL = bundled
        }
        config.devTestInstall = state.devTestInstall || config.devTestInstall
        if state.tokenPresent, let token = TelegramTokenStore.loadToken() {
            config.telegramToken = token
            config.skipTelegramForNow = false
        }
    }
}
