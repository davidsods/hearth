import Foundation

/// Drives the setup wizard's Telegram step the way a new user does. Synthetic tokens and a temporary folder only.
@main
struct TelegramSetupChecks {
    private static let good = "123456789:SyntheticSyntheticSyntheticSynthetic"
    private static let wrong = "111111111:WrongWrongWrongWrongWrongWrongWrong"

    @MainActor
    static func main() async throws {
        let paths = HearthPaths(support: URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true))

        // A new user has nothing saved, so what they type has to be enough to continue.
        var config = OnboardingStore(
            repoRootURL: paths.appSupportDirectory, ollamaModel: "llama3.2", telegramToken: "", allowedChatIds: "",
            allowUnrestricted: false, skipTelegramForNow: false, skipIMessageForNow: true,
            imessageAllowUnrestricted: false, devTestInstall: false
        )
        precondition(config.telegramProblem != nil, "An empty token cannot continue")
        config.telegramToken = " \(good)\n"
        precondition(config.telegramProblem != nil, "Without a chat ID the bot would ignore everyone")
        config.allowedChatIds = "42, someone"
        precondition(config.telegramProblem != nil, "A chat ID that is not a number stops the daemon")
        config.allowedChatIds = "42, -100123"
        precondition(config.telegramProblem == nil)
        let detected = await OnboardingDetection.evaluate(config: config)
        precondition(detected.telegramReady, "A typed token enables Install")
        config.telegramToken = "not a token"
        precondition(config.telegramProblem != nil)
        config.allowedChatIds = ""
        config.allowUnrestricted = true
        config.telegramToken = good
        precondition(config.telegramProblem == nil)

        // The first attempt saves a wrong token. Correcting it has to reach .env and the running daemon.
        config.allowUnrestricted = false
        config.allowedChatIds = "42"
        config.telegramToken = wrong
        config.didEditTelegram = true
        var events = try await setUp(config, paths, installed: false, configurationReady: false, running: false)
        precondition(events == ["bootstrap", "load"], "\(events)")
        precondition(values(paths)["HEARTH_TELEGRAM_BOT_TOKEN"] == wrong)
        let custom = "# Keep me\nHEARTH_CUSTOM=yes\n"
        try (String(contentsOf: paths.envFile, encoding: .utf8) + custom)
            .write(to: paths.envFile, atomically: true, encoding: .utf8)
        // An installer copy is read before .env, so it must not bring the wrong token back.
        let vault = TelegramTokenStore.vaultTokenURL(paths: paths)
        try FileManager.default.createDirectory(at: vault.deletingLastPathComponent(), withIntermediateDirectories: true)
        try "\(wrong)\n".write(to: vault, atomically: true, encoding: .utf8)

        config.telegramToken = " \(good) "
        config.allowedChatIds = "42, 43"
        events = try await setUp(config, paths, installed: true, configurationReady: true, running: true)
        precondition(events == ["unload", "load"], "\(events)")
        let env = try String(contentsOf: paths.envFile, encoding: .utf8)
        precondition(!env.contains(wrong), "The rejected token is removed")
        precondition(env.contains(custom), "Other settings are preserved")
        let saved = values(paths)
        precondition(saved["HEARTH_TELEGRAM_BOT_TOKEN"] == good)
        precondition(saved["HEARTH_TELEGRAM_ALLOWED_CHAT_IDS"] == "42,43")
        precondition(saved["HEARTH_CHANNEL_TELEGRAM_ENABLED"] == "true")
        precondition(saved["HEARTH_OLLAMA_MODEL"] == "llama3.2")
        let copy = try String(contentsOf: vault, encoding: .utf8)
        precondition(copy == "\(good)\n", "The older copy is replaced")
        for file in [paths.envFile, vault] {
            let mode = try FileManager.default.attributesOfItem(atPath: file.path)[.posixPermissions] as? NSNumber
            precondition(mode?.intValue == 0o600, "\(file.lastPathComponent) is private")
        }

        // Reopening the wizard keeps the saved chat IDs, and an unchanged finish leaves the daemon alone.
        var reopened = config
        reopened.didEditTelegram = false
        reopened.allowedChatIds = ""
        reopened.allowUnrestricted = true
        reopened.loadSavedTelegramAccess(at: paths)
        precondition(reopened.allowedChatIds == "42,43" && !reopened.allowUnrestricted)
        events = try await setUp(reopened, paths, installed: true, configurationReady: true, running: true)
        precondition(events.isEmpty, "\(events)")
        let unchanged = try String(contentsOf: paths.envFile, encoding: .utf8)
        precondition(unchanged == env)
    }

    private static func values(_ paths: HearthPaths) -> [String: String] {
        EnvConfigStore.statusEnvironment(base: [:], file: paths.envFile)
    }

    @MainActor
    private static func setUp(
        _ config: OnboardingStore, _ paths: HearthPaths, installed: Bool, configurationReady: Bool, running: Bool
    ) async throws -> [String] {
        var events: [String] = []
        let finished = try await AppState.runOnboardingSetup(
            config: config, paths: paths, environment: [:], installed: installed,
            configurationReady: configurationReady, running: running, deferredDownload: false,
            bootstrap: { events.append("bootstrap") }, unload: { events.append("unload") },
            load: { events.append("load") }, waitForStability: {},
            checkHealth: { .init(state: .working, summary: "", fixAction: "none", fixLabel: "", crashLoop: false) }
        )
        precondition(finished)
        return events
    }
}
