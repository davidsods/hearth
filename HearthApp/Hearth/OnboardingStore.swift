import Foundation

struct OnboardingStore {
    static let completedKey = "hearth.onboarding.completed"
    static let devTestInstallKey = "hearth.devTestInstall"
    var repoRootURL: URL
    var ollamaModel: String
    var telegramToken: String
    var allowedChatIds: String
    var allowUnrestricted: Bool
    var skipTelegramForNow: Bool
    var skipIMessageForNow: Bool
    var imessageAllowUnrestricted: Bool
    var telegramPairingCode: String

    var devTestInstall: Bool

    static func initial() -> OnboardingStore {
        let defaults = UserDefaults.standard
        let devTest = defaults.bool(forKey: devTestInstallKey)
        let defaultRepo = HearthPaths.shared.defaultRepoRootFromBundle()
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("hearth")
        var store = OnboardingStore(
            repoRootURL: defaultRepo,
            ollamaModel: "hearth-llama3.2",
            telegramToken: "",
            allowedChatIds: "",
            allowUnrestricted: devTest,
            skipTelegramForNow: false,
            skipIMessageForNow: devTest,
            imessageAllowUnrestricted: true,
            telegramPairingCode: TelegramPairingStore.generateCode(),
            devTestInstall: devTest
        )
        OnboardingDetection.applyInstallState(&store)
        let envAllow = TelegramAllowlistStore.loadAllowedChatIdsFromEnv()
        if !envAllow.isEmpty {
            store.allowedChatIds = envAllow
        }
        if store.telegramToken.isEmpty, let token = TelegramTokenStore.loadToken() {
            store.telegramToken = token
            store.skipTelegramForNow = false
        }
        return store
    }
}