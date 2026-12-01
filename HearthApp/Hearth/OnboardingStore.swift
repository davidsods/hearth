import Foundation

struct OnboardingStore {
    static let completedKey = "hearth.onboarding.completed"

    var repoRootURL: URL
    var ollamaModel: String
    var telegramToken: String
    var allowedChatIds: String
    var allowUnrestricted: Bool
    var skipTelegramForNow: Bool
    var skipIMessageForNow: Bool
    var imessageAllowUnrestricted: Bool

    static func initial() -> OnboardingStore {
        let defaultRepo = HearthPaths.shared.defaultRepoRootFromBundle()
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("hearth")
        return OnboardingStore(
            repoRootURL: defaultRepo,
            ollamaModel: "llama3.2",
            telegramToken: "",
            allowedChatIds: "",
            allowUnrestricted: false,
            skipTelegramForNow: false,
            skipIMessageForNow: false,
            imessageAllowUnrestricted: true
        )
    }
}