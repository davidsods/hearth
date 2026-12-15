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

    var devTestInstall: Bool

    static func initial() -> OnboardingStore {
        let defaults = UserDefaults.standard
        let devTest = defaults.bool(forKey: devTestInstallKey)
        let defaultRepo = HearthPaths.shared.defaultRepoRootFromBundle()
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("hearth")
        var store = OnboardingStore(
            repoRootURL: defaultRepo,
            ollamaModel: "hearth-nanbeige-Nanbeige4.3-3B-q6_k",
            telegramToken: "",
            allowedChatIds: "",
            allowUnrestricted: devTest,
            skipTelegramForNow: false,
            skipIMessageForNow: devTest,
            imessageAllowUnrestricted: true,
            devTestInstall: devTest
        )
        OnboardingDetection.applyInstallState(&store)
        if store.telegramToken.isEmpty, let token = TelegramTokenStore.loadToken() {
            store.telegramToken = token
            store.skipTelegramForNow = false
        }
        return store
    }
}