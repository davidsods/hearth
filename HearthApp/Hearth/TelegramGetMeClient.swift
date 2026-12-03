import Foundation

struct TelegramGetMeResult: Equatable {
    let ok: Bool
    let displayName: String
    let username: String
    let errorMessage: String
}

enum TelegramGetMeClient {
    private struct APIEnvelope: Decodable {
        let ok: Bool
        let description: String?
        let result: BotUser?
    }

    private struct BotUser: Decodable {
        let username: String?
        let first_name: String?
    }

    static func validate(token: String) async -> TelegramGetMeResult {
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            return TelegramGetMeResult(
                ok: false,
                displayName: "",
                username: "",
                errorMessage: "Paste the bot token from BotFather."
            )
        }
        guard let url = URL(string: "https://api.telegram.org/bot\(trimmed)/getMe") else {
            return TelegramGetMeResult(
                ok: false,
                displayName: "",
                username: "",
                errorMessage: "That token does not look valid."
            )
        }
        do {
            let (data, _) = try await URLSession.shared.data(from: url)
            let decoded = try JSONDecoder().decode(APIEnvelope.self, from: data)
            guard decoded.ok, let user = decoded.result else {
                let detail = decoded.description ?? "Telegram rejected that token."
                return TelegramGetMeResult(ok: false, displayName: "", username: "", errorMessage: detail)
            }
            let username = user.username ?? ""
            let first = user.first_name ?? ""
            let line: String
            if !first.isEmpty, !username.isEmpty {
                line = "\(first) (@\(username))"
            } else if !username.isEmpty {
                line = "@\(username)"
            } else if !first.isEmpty {
                line = first
            } else {
                line = "Bot verified"
            }
            return TelegramGetMeResult(ok: true, displayName: line, username: username, errorMessage: "")
        } catch {
            return TelegramGetMeResult(
                ok: false,
                displayName: "",
                username: "",
                errorMessage: "Could not reach Telegram. Check your network and try again."
            )
        }
    }
}