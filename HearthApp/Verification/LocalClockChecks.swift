import Foundation

@main struct LocalClockChecks {
    struct Fixture: Decodable { let prompt, reply: String }
    enum Captured: Error { case payload }

    static func main() async throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let defaults = UserDefaults.standard
        defaults.removeObject(forKey: OllamaService.macLocalClockFlag)
        let user = FirstLocalChatMessage(role: "user", content: fixture.prompt)
        var messages = [user]
        var now = ISO8601DateFormatter().date(from: "2026-01-01T03:59:59Z")!
        var zone = TimeZone(identifier: "America/Halifax")!
        var verified = false
        var samples = 0
        var calls = [String]()
        var prompts = [String]()

        func capture() async throws {
            calls = []
            do {
                _ = try await OllamaService.localReply(model: "synthetic", messages: messages, request: { path, body in
                    calls.append(path)
                    switch path {
                    case "show": return Data(#"{"model_info":{}}"#.utf8)
                    case "status":
                        precondition(body == nil)
                        return Data((verified ? #"{"cloud":{"disabled":true}}"# : "{}").utf8)
                    case "chat":
                        let rows = body?["messages"] as! [[String: String]]
                        precondition(rows.first?["role"] == "system")
                        precondition(rows.dropFirst().compactMap { $0["content"] } == messages.map(\.content))
                        prompts.append(rows[0]["content"]!)
                        throw Captured.payload
                    default: fatalError("Unexpected request")
                    }
                }, guardRoot: root, python: root, clock: {
                    precondition(calls == ["show", "status"])
                    samples += 1
                    return (now, zone)
                })
                fatalError("No real reply expected")
            } catch Captured.payload {
                precondition(verified && calls == ["show", "status", "chat"])
            } catch is OllamaService.UnverifiedRuntime {
                precondition(!verified && calls == ["show", "status"])
            }
        }

        try await capture()
        precondition(samples == 0 && prompts.isEmpty)
        verified = true
        try await capture()
        precondition(samples == 0 && prompts.count == 1)
        precondition(prompts[0]
            == "You are Hearth, a local chat assistant. You can explain and draft in chat. You have no tools in this conversation. Never claim to have read connected data, scheduled a reminder, or taken an action.")
        defaults.set(true, forKey: OllamaService.macLocalClockFlag)
        try await capture()
        messages += [.init(role: "assistant", content: "I can help with dates."), user]
        now.addTimeInterval(1)
        try await capture()
        zone = TimeZone(identifier: "Asia/Kathmandu")!
        try await capture()
        precondition(samples == 3 && prompts.count == 4)
        precondition(prompts[1].contains("Wednesday, 2025-12-31 23:59:59 -04:00 (America/Halifax)"))
        precondition(prompts[2].contains("Thursday, 2026-01-01 00:00:00 -04:00 (America/Halifax)"))
        precondition(prompts[3].contains("Thursday, 2026-01-01 09:45:00 +05:45 (Asia/Kathmandu)"))
        for prompt in prompts.dropFirst() {
            precondition(prompt.contains("no tools") && prompt.contains("cannot check live conditions"))
            precondition(!prompt.contains(fixture.reply))
        }
    }
}