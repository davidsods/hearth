import SwiftUI

struct TelegramLinkStore {
    struct Bot: Decodable {
        static let usernamePattern = #/[A-Za-z0-9_]+/#
        let botId: Int64
        let username: String

        var url: URL? {
            guard username.wholeMatch(of: Self.usernamePattern) != nil else { return nil }
            return URL(string: "https://t.me/\(username)")
        }
    }

    struct LinkState: Codable {
        enum Phase: String, Codable { case pending, approved }
        var state: Phase
        let botId: Int64
        let requestId: String
        var target: String?
        var expires: Double?
        var chatId: Int64?
    }

    struct Receipt: Codable {
        let botId: Int64
        let requestId: String
        let chatId: Int64
    }

    let support: URL
    private var stateURL: URL { file("telegram-link.json") }
    private var receiptURL: URL { file("telegram-link-receipt.json") }
    var bot: Bot? { read(file("telegram-link-bot.json")) }
    var state: LinkState? { read(stateURL) }

    private func file(_ name: String) -> URL { support.appendingPathComponent("data").appendingPathComponent(name) }
    private func read<T: Decodable>(_ url: URL) -> T? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        return try? JSONDecoder().decode(T.self, from: data)
    }

    static func target(_ input: String) -> String? {
        let value = input.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if let id = Int64(value), id > 0, String(id) == value { return value }
        guard value.hasPrefix("@"), value.count <= 33,
              value.dropFirst().wholeMatch(of: Bot.usernamePattern) != nil else { return nil }
        return value
    }

    private enum LinkError: Error { case unavailable }

    func begin(target: String, now: Date = Date()) throws {
        guard let target = Self.target(target), let bot, bot.botId > 0, bot.url != nil,
              state?.state != .approved else { throw LinkError.unavailable }
        try save(.init(state: .pending, botId: bot.botId, requestId: UUID().uuidString.lowercased(),
                       target: target, expires: now.timeIntervalSince1970 + 300))
    }

    func verifiedChat(in state: LinkState, now: Date) -> Int64? {
        guard let receipt: Receipt = read(receiptURL), receipt.requestId == state.requestId,
              receipt.botId == state.botId, receipt.chatId > 0 else { return nil }
        if state.state == .approved { return state.chatId == receipt.chatId ? receipt.chatId : nil }
        guard bot?.botId == state.botId, (state.expires ?? 0) > now.timeIntervalSince1970 else { return nil }
        if let id = state.target.flatMap(Int64.init), id != receipt.chatId { return nil }
        return receipt.chatId
    }

    func approve(requestId: String, now: Date = Date()) throws {
        guard let current = state, current.state == .pending, current.requestId == requestId,
              let chatId = verifiedChat(in: current, now: now) else { throw LinkError.unavailable }
        try save(.init(state: .approved, botId: current.botId, requestId: requestId, chatId: chatId))
    }

    func disconnect() throws {
        do { try FileManager.default.removeItem(at: stateURL) }
        catch CocoaError.fileNoSuchFile { }
        try? FileManager.default.removeItem(at: receiptURL)
    }

    private func save(_ state: LinkState) throws {
        try JSONEncoder().encode(state).write(to: stateURL, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: stateURL.path)
    }
}

struct TelegramConnection: View {
    static func enabled(in support: URL) -> Bool {
        let key = "HEARTH_NB_TELEGRAM_PAIRING"
        let value = EnvConfigStore.statusEnvironment(
            base: ProcessInfo.processInfo.environment, file: HearthPaths(support: support).envFile
        ) { $0 == key }[key]
        return ["1", "true", "yes", "on"].contains(value?.lowercased())  // the same values the service accepts
    }

    let store: TelegramLinkStore
    @State private var account = ""
    @State private var now = Date()
    @State private var error: String?

    var body: some View {
        let state = store.state, bot = store.bot
        VStack(alignment: .leading, spacing: 10) {
            Divider()
            Text("Telegram").font(.headline).accessibilityAddTraits(.isHeader)
            Text("Telegram is optional. Hearth’s model runs on this Mac. Telegram carries the messages you send and the replies you receive.")
            Text("Your approved Telegram chat is a separate conversation with the same Hearth assistant.")
            if let state, state.state == .approved {
                if let id = store.verifiedChat(in: state, now: now), bot?.botId == state.botId {
                    LabeledContent("Linked Telegram chat", value: String(id))
                } else {
                    Text("Your linked Telegram chat is unavailable.")
                }
                Button("Disconnect Telegram", role: .destructive) { change { try store.disconnect() } }
            } else if let state, (state.expires ?? 0) > now.timeIntervalSince1970,
                      let bot, bot.botId == state.botId, let url = bot.url {
                if let id = store.verifiedChat(in: state, now: now) {
                    LabeledContent("Verified Telegram chat", value: String(id))
                    Button("Approve Chat") { change { try store.approve(requestId: state.requestId) } }
                } else {
                    Link("Open @\(bot.username) in Telegram", destination: url)
                    Text("Send /pair from your private chat and tap Confirm chat. Then return here to approve access.")
                }
                Button("Cancel Linking") { change { try store.disconnect() } }
            } else if bot?.url != nil {
                if state != nil { Text("Your link request ended. Start a new one to try again.") }
                TextField("Your Telegram @username or chat ID", text: $account)
                Button("Link Telegram") { change { try store.begin(target: account) } }
                    .disabled(TelegramLinkStore.target(account) == nil)
            } else {
                Text("Telegram pairing is unavailable. Set up the Hearth Telegram bot and try again.")
            }
            if let error { Text(error).foregroundStyle(.red) }
        }
        .onReceive(Timer.publish(every: 1, on: .main, in: .common).autoconnect()) { now = $0 }
    }

    private func change(_ action: () throws -> Void) {
        do { try action(); error = nil }
        catch { self.error = "Hearth couldn’t update the Telegram link. Try again." }
        now = Date()
    }
}
