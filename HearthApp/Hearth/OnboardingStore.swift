import Foundation

struct OnboardingStore {
    static let completedKey = "hearth.onboarding.completed"
    static let devTestInstallKey = "hearth.devTestInstall"
    static let preservedTelegramTokenKey = "hearth.preservedTelegramToken"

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
        let preserved = defaults.string(forKey: preservedTelegramTokenKey) ?? ""
        return OnboardingStore(
            repoRootURL: defaultRepo,
            ollamaModel: "llama3.2",
            telegramToken: preserved,
            allowedChatIds: "",
            allowUnrestricted: devTest,
            skipTelegramForNow: false,
            skipIMessageForNow: devTest,
            imessageAllowUnrestricted: true,
            devTestInstall: devTest
        )
    }
}