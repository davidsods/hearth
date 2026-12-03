import AppKit
import Foundation

enum TelegramBotFatherLink {
    static let tgURL = URL(string: "tg://resolve?domain=BotFather")!
    static let httpsURL = URL(string: "https://t.me/BotFather")!
    static let webURL = URL(string: "https://web.telegram.org/k/#@BotFather")!
    static let appStoreURL = URL(string: "https://apps.apple.com/app/telegram/id947648944")!

    /// Opens Telegram to BotFather, falling back to the HTTPS chat link.
    static func openBotFather() {
        if NSWorkspace.shared.open(tgURL) {
            return
        }
        NSWorkspace.shared.open(httpsURL)
    }

    static func openTelegramDownload() {
        NSWorkspace.shared.open(appStoreURL)
    }

    static func openTelegramWeb() {
        NSWorkspace.shared.open(webURL)
    }
}