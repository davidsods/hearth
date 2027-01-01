import Foundation

@main struct LocalClockChecks {
    struct Fixture: Decodable { let prompt, reply: String }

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
                let reply = try await OllamaService.localReply(model: "synthetic", messages: messages, request: { path, body in
                    calls.append(path)
                    switch path {
                    case "show": return Data(#"{"model_info":{}}"#.utf8)
                    case "status":
                        precondition(body == nil)
                        return Data((verified ? #"{"cloud":{"disabled":true}}"# : "{}").utf8)
                    case "chat":
                        let rows = body?["messages"] as! [[String: String]]
                        precondition(rows.first?["role"] == "system")
                        precondition(Array(rows.dropFirst()) == messages.map {
                            ["role": $0.role, "content": $0.content]
                        })
                        prompts.append(rows[0]["content"]!)
                        let message = FirstLocalChatMessage(role: "assistant", content: fixture.reply)
                        return try JSONEncoder().encode(["message": message])
                    default: fatalError("Unexpected request")
                    }
                }, guardRoot: root, python: URL(fileURLWithPath: "/usr/bin/python3"), clock: {
                    precondition(calls == ["show", "status"])
                    samples += 1
                    return (now, zone)
                })
                precondition(verified && calls == ["show", "status", "chat"])
                precondition(reply.role == "assistant" && reply.content == fixture.reply)
                messages.append(reply)
            } catch is OllamaService.UnverifiedRuntime {
                precondition(!verified && calls == ["show", "status"])
            }
        }

        // Unset preference: still no clock sample while the runtime is unverified.
        defaults.removeObject(forKey: OllamaService.macLocalClockFlag)
        try await capture()
        precondition(samples == 0 && prompts.isEmpty)
        // Explicit false: exact previous prompt, clock never sampled.
        defaults.set(false, forKey: OllamaService.macLocalClockFlag)
        verified = true
        try await capture()
        precondition(samples == 0 && prompts.count == 1)
        precondition(prompts[0]
            == "You are Hearth, a local chat assistant. You can explain and draft in chat. You have no tools in this conversation. Never claim to have read connected data, scheduled a reminder, or taken an action. As a private assistant running on the user's Mac, lead with Mac apps and other on-Mac options such as TextEdit, Numbers, Reminders, and Calendar before cloud services, and say what you can explain or draft in chat when you cannot take an action.",
            "The clock-off request must use the full base prompt.")
        // An existing opt-out stored as a string still means off.
        defaults.set("false", forKey: OllamaService.macLocalClockFlag)
        try await capture()
        precondition(samples == 0 && prompts.count == 2)
        // Unset preference now defaults on.
        messages = [user]
        defaults.removeObject(forKey: OllamaService.macLocalClockFlag)
        try await capture()
        messages.append(user)
        now.addTimeInterval(1)
        try await capture()
        messages.append(user)
        zone = TimeZone(identifier: "Asia/Kathmandu")!
        try await capture()
        messages.append(user)
        zone = TimeZone(identifier: "Etc/UTC")!
        try await capture()
        precondition(samples == 4 && prompts.count == 6)
        precondition(prompts[2].contains("Wednesday, 2025-12-31 23:59:59 -04:00 (America/Halifax)"))
        precondition(prompts[3].contains("Thursday, 2026-01-01 00:00:00 -04:00 (America/Halifax)"))
        precondition(prompts[4].contains("Thursday, 2026-01-01 09:45:00 +05:45 (Asia/Kathmandu)"))
        precondition(prompts[5].contains("Thursday, 2026-01-01 04:00:00 +00:00 (Etc/UTC)"))
        for prompt in prompts.dropFirst(2) {
            precondition(prompt.contains("no tools") && prompt.contains("cannot check live conditions"))
            precondition(!prompt.contains(fixture.reply))
        }
        // Explicit true (existing opt-in) still samples the clock and includes it.
        messages.append(user)
        defaults.set(true, forKey: OllamaService.macLocalClockFlag)
        try await capture()
        precondition(samples == 5 && prompts.count == 7)
        precondition(prompts[6].contains("Thursday, 2026-01-01 04:00:00 +00:00 (Etc/UTC)"))
        precondition(prompts[6].contains("no tools") && prompts[6].contains("cannot check live conditions"))
    }
}
