import Foundation

enum TelegramAllowlistStore {
    static func loadAllowedChatIdsFromEnv() -> String {
        let envURL = HearthPaths.shared.envFile
        guard let contents = try? String(contentsOf: envURL, encoding: .utf8) else { return "" }
        for line in contents.components(separatedBy: .newlines) {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            guard trimmed.hasPrefix("HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=") else { continue }
            return trimmed.replacingOccurrences(of: "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=", with: "")
                .trimmingCharacters(in: .whitespaces)
        }
        return ""
    }

    static func isAllowlistConfigured(config: OnboardingStore) -> Bool {
        if config.allowUnrestricted { return true }
        let fromConfig = config.allowedChatIds
            .split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .contains { !$0.isEmpty }
        if fromConfig { return true }
        let fromEnv = loadAllowedChatIdsFromEnv()
            .split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .contains { !$0.isEmpty }
        return fromEnv || TelegramPairingStore.pairingCompletedOnDisk()
    }
}