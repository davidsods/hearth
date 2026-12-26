import Foundation

/// Load Telegram token from disk without logging or displaying it.
enum TelegramTokenStore {
    private static let preserveRelative = ".hearth/telegram-bot-token"

    static func preservedTokenURL() -> URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(preserveRelative)
    }

    static func vaultTokenURL(paths: HearthPaths = .shared) -> URL {
        paths.appSupportDirectory
            .appendingPathComponent("secrets/telegram-bot-token")
    }

    static func loadToken() -> String? {
        if let fromVault = readTokenFile(vaultTokenURL()) {
            return fromVault
        }
        if let fromFile = readTokenFile(preservedTokenURL()) {
            return fromFile
        }
        return readTokenFromEnv()
    }

    /// Installer copies are read before .env, so an older one must not outlive a token the user just entered.
    static func replaceSavedCopy(with token: String, paths: HearthPaths) throws {
        let vault = vaultTokenURL(paths: paths)
        guard let copy = readTokenFile(vault) ?? readTokenFile(preservedTokenURL()), copy != token else { return }
        try FileManager.default.createDirectory(
            at: vault.deletingLastPathComponent(), withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700]
        )
        try "\(token)\n".write(to: vault, atomically: true, encoding: .utf8)
        try EnvConfigStore.makePrivate(vault)
    }

    static func isConfigured() -> Bool {
        guard let token = loadToken() else { return false }
        return !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    /// User-visible status only (masked suffix).
    static func connectedStatusLine() -> String? {
        guard let token = loadToken()?.trimmingCharacters(in: .whitespacesAndNewlines), !token.isEmpty else {
            return nil
        }
        if token.count < 4 {
            return "Telegram bot connected"
        }
        return "Telegram bot connected (…\(token.suffix(4)))"
    }

    private static func readTokenFile(_ url: URL) -> String? {
        guard let data = try? Data(contentsOf: url),
              let raw = String(data: data, encoding: .utf8) else { return nil }
        let token = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        return token.isEmpty ? nil : token
    }

    private static func readTokenFromEnv() -> String? {
        let envURL = HearthPaths.shared.envFile
        guard let contents = try? String(contentsOf: envURL, encoding: .utf8) else { return nil }
        for line in contents.components(separatedBy: .newlines) {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            guard trimmed.hasPrefix("HEARTH_TELEGRAM_BOT_TOKEN=") else { continue }
            let value = trimmed.replacingOccurrences(of: "HEARTH_TELEGRAM_BOT_TOKEN=", with: "")
            let token = value.trimmingCharacters(in: .whitespaces)
            return token.isEmpty ? nil : token
        }
        return nil
    }
}