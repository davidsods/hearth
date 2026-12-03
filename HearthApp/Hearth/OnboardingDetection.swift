import Foundation

struct OnboardingDetectionResult: Equatable {
    var repoReady: Bool
    var ollamaReachable: Bool
    var modelReady: Bool
    var telegramReady: Bool
    var venvReady: Bool
    var daemonHealthy: Bool
    var envFileReady: Bool

    /// Install can start once a Telegram token is saved (daemon must run to accept /start pairing).
    var prerequisitesMet: Bool {
        repoReady && ollamaReachable && modelReady && (telegramTokenReady || telegramReady)
    }

    var telegramTokenReady: Bool = false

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
        let modelOK: Bool
        if reachable {
            modelOK = await OllamaService.isModelAvailable(config.ollamaModel)
        } else {
            modelOK = false
        }
        let tokenOK = config.skipTelegramForNow || TelegramTokenStore.isConfigured()
        let telegramOK: Bool
        if config.skipTelegramForNow {
            telegramOK = true
        } else if config.allowUnrestricted && config.devTestInstall {
            telegramOK = tokenOK
        } else {
            telegramOK = tokenOK && TelegramAllowlistStore.isAllowlistConfigured(config: config)
        }
        let venvOK = FileManager.default.fileExists(atPath: paths.venvPython.path)
        let daemonUp = DaemonManager.shared.isDaemonProcessRunning()
        let envOK = FileManager.default.fileExists(atPath: paths.envFile.path)
            && envHasTelegramToken()
        return OnboardingDetectionResult(
            repoReady: repoOK,
            ollamaReachable: reachable,
            modelReady: modelOK,
            telegramTokenReady: tokenOK,
            telegramReady: telegramOK,
            venvReady: venvOK,
            daemonHealthy: daemonUp,
            envFileReady: envOK
        )
    }

    private static func envHasTelegramToken() -> Bool {
        TelegramTokenStore.isConfigured()
    }

    static func applyInstallState(_ config: inout OnboardingStore) {
        let paths = HearthPaths.shared
        guard let state = InstallState.load(from: paths.appSupportDirectory) else { return }
        if OnboardingDetection.daemonLayoutValid(at: URL(fileURLWithPath: state.repoPath, isDirectory: true)) {
            config.repoRootURL = URL(fileURLWithPath: state.repoPath, isDirectory: true)
        } else if let bundled = paths.bundledDaemonRoot() {
            config.repoRootURL = bundled
        }
        if !state.ollamaModel.isEmpty {
            config.ollamaModel = state.ollamaModel
        }
        config.devTestInstall = state.devTestInstall || config.devTestInstall
        if state.tokenPresent, let token = TelegramTokenStore.loadToken() {
            config.telegramToken = token
            config.skipTelegramForNow = false
        }
    }
}