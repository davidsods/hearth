import Foundation

@main
struct FirstLaunchChecks {
    static func require(_ condition: @autoclosure () -> Bool, _ message: String) {
        if !condition() {
            FileHandle.standardError.write(Data((message + "\n").utf8))
            exit(1)
        }
    }

    struct Fixture: Decodable {
        let prompt: String
        let failure: String
        let cloudEnabledStatus: String
        let localOnlyStatus: String
        let unknownStatusMessage: String
        let progress: String
        let outcomes: [String]
    }

    @MainActor
    static func checkReadiness(_ fixture: Fixture, defaults: UserDefaults, alreadyLocal: Bool) async {
        let flow = FirstLaunchFlow(defaults: defaults)
        var checks = 0, preparations = 0
        func attempt(_ response: String?, expecting expected: FirstLaunchFlow.Runtime) async {
            let previousChecks = checks
            await flow.prepare { _ in
                let status = await OllamaService.cloudStatus { path, payload in
                    require(path == "status" && payload == nil, "Only a status check is allowed.")
                    checks += 1
                    guard let response else { throw URLError(.badServerResponse) }
                    return Data(response.utf8)
                }
                return await FirstLaunchMac.checkReadiness(status) {
                    preparations += 1
                    return .ready("synthetic:model")
                }
            }
            require(checks == previousChecks + 1, "Try Again must request fresh status.")
            require(flow.runtime == expected && !flow.working, "Wrong recovery state.")
            flow.showConnections()
            if case .ready = expected {
                require(flow.stage == .connections && preparations == 1, "Local setup did not resume.")
            } else {
                require(flow.stage == .welcome && preparations == 0, "Unverified service advanced setup.")
            }
        }
        if alreadyLocal {
            await attempt(fixture.localOnlyStatus, expecting: .ready("synthetic:model"))
            return
        }
        for missing in [nil, "{}", "invalid", #"{"cloud":{"disabled":"true"}}"#, #"{"cloud":{"disabled":1}}"#] {
            await attempt(missing, expecting: .failed(fixture.unknownStatusMessage))
        }
        await attempt(fixture.cloudEnabledStatus, expecting: .cloudEnabled)
        await attempt(fixture.localOnlyStatus, expecting: .ready("synthetic:model"))
    }

    @MainActor
    static func main() async throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let suite = "hearth-test-" + UUID().uuidString
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        require(!FirstLaunch.isActive(in: defaults), "First launch must default off.")
        defaults.set(true, forKey: FirstLaunch.flag)
        require(FirstLaunch.isActive(in: defaults), "A fresh install should enter first launch.")
        defaults.set(true, forKey: OnboardingStore.completedKey)
        require(!FirstLaunch.isActive(in: defaults), "A legacy install should keep its existing entry point.")
        defaults.removeObject(forKey: OnboardingStore.completedKey)

        await checkReadiness(fixture, defaults: defaults, alreadyLocal: true)
        await checkReadiness(fixture, defaults: defaults, alreadyLocal: false)
        let expected: [String: FirstLaunchOutcome] = [
            "connected": .connected, "denied": .denied, "skipped": .skipped, "failed": .failed
        ]
        let connections = FirstLaunchConnection.allCases
        let outcomes = fixture.outcomes.compactMap { expected[$0] }
        require(outcomes.count == connections.count, "Invalid fixture.")
        let adapterResults = Dictionary(uniqueKeysWithValues: zip(connections, outcomes))
        var requested: [FirstLaunchConnection] = []
        var walksThroughRuntime = 0
        var alreadyGranted: Set<FirstLaunchConnection> = []
        var reportProgress: FirstLaunchFlow.Progress?
        let flow = FirstLaunchFlow(defaults: defaults)
        let prepare: (@escaping FirstLaunchFlow.Progress) async -> FirstLaunchFlow.Runtime = { onProgress in
            require(flow.runtime == .preparing(), "Runtime progress must reset before each attempt.")
            onProgress("pulling synthetic-layer 42% 42 MB/100 MB")
            require(flow.runtime == .preparing(fixture.progress), "The callback must update the welcome progress label.")
            reportProgress = onProgress
            walksThroughRuntime += 1
            return walksThroughRuntime == 1 ? .failed(fixture.failure) : .ready("synthetic:model")
        }
        let permission: (FirstLaunchConnection, Bool) async -> FirstLaunchOutcome = { connection, request in
            if !request { return alreadyGranted.contains(connection) ? .connected : .pending }
            requested.append(connection)
            return adapterResults[connection] ?? .failed
        }

        require(flow.stage == .welcome, "A synthetic fresh install must start at Welcome.")
        await flow.prepare(using: prepare)
        reportProgress?("pulling synthetic-layer 100%")
        require(flow.runtime == .failed(fixture.failure), "Runtime failure must be shown.")
        flow.showConnections()
        require(flow.stage == .welcome, "Failed setup must stay on Welcome.")
        await flow.prepare(using: prepare)
        flow.showConnections()
        require(flow.stage == .connections, "A successful retry should reach connections.")
        await flow.checkConnections(using: permission)
        require(requested.isEmpty, "Viewing the checklist must not request access.")
        flow.begin([.calendar])
        await flow.resolveCurrent(connect: true, using: permission)
        require(requested == [.calendar] && flow.current == nil, "Connect one should return to the checklist.")
        require(flow.outcome(.calendar) == .connected, "Connect one should show the actual grant.")
        require(connections.dropFirst().allSatisfy { flow.outcome($0) == .pending }, "Other connections must stay unconnected.")
        alreadyGranted.insert(.calendar)
        await flow.checkConnections(using: permission)

        flow.begin(connections)
        for connection in connections.dropFirst() {
            require(flow.current == connection, "Connect All should prompt in order and reuse existing access.")
            await flow.resolveCurrent(connect: connection != .files, using: permission)
        }
        require(requested == [.calendar, .email, .notifications], "Denial or skip must not block the next permission.")
        require(connections.map { flow.outcome($0) } == outcomes, "Checklist must show every actual result.")
        require(FirstLaunchConnection.email.settingsURL.scheme == "x-apple.systempreferences", "Denied access must offer System Settings.")
        flow.finish()
        require(flow.stage == .chat && FirstLaunch.suggestion == fixture.prompt, "First chat should show the suggested request.")

        let reopened = FirstLaunchFlow(defaults: defaults)
        require(reopened.stage == .chat, "Completed first launch should reopen in chat.")
        defaults.removeObject(forKey: FirstLaunch.modelKey)
        let skipped = FirstLaunchFlow(defaults: defaults)
        await skipped.prepare { _ in .ready("synthetic:model") }
        skipped.showConnections()
        skipped.finish()
        require(skipped.stage == .chat, "Skip for now should reach chat without any permissions.")
        let deniedFlow = FirstLaunchFlow(defaults: defaults)
        var permissionStatus = FirstLaunchOutcome.denied
        let statusProbe: FirstLaunchFlow.Permission = { _, _ in permissionStatus }
        deniedFlow.begin([.calendar])
        await deniedFlow.resolveCurrent(connect: true, using: statusProbe)
        require(deniedFlow.outcome(.calendar) == .denied, "A denied permission should stay denied.")
        permissionStatus = .pending
        await deniedFlow.checkConnections(using: statusProbe)
        require(deniedFlow.outcome(.calendar) == .pending, "Check Again must clear a stale denial when macOS returns an undetermined status.")
        try await checkNativeReply(fixture.prompt)
    }

    static func checkNativeReply(_ prompt: String) async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let python = URL(fileURLWithPath: CommandLine.arguments[2])
        let history = URL(fileURLWithPath: CommandLine.arguments[3])
        let user = FirstLocalChatMessage(role: "user", content: prompt)
        let secret = "synthetic-user-credential"
        let preview = history.appendingPathComponent("local-chat-v2.json")
        let file = history.appendingPathComponent("local-chat-v3.json")
        let credential = FirstLocalChatMessage(role: "user", content: "\(prompt)\nBearer \(secret)")
        try FileManager.default.createDirectory(at: history, withIntermediateDirectories: true)
        try JSONEncoder().encode([credential]).write(to: preview)
        require(FirstLocalChatHistory.load(from: history).isEmpty, "Unsafe preview history must never load.")
        require(!FileManager.default.fileExists(atPath: preview.path), "The unsafe preview file must be discarded.")
        var policy: String? = #"{"cloud":{"disabled":true}}"#
        var reply = "<think>private chain</think><tool_call>synthetic tool</tool_call>Ready. Bearer synthetic-credential"
        var echoSystem = false
        var modelInfo = #"{"model_info":{}}"#
        var transcripts: [[[String: String]]] = []
        let request: OllamaService.LocalRequest = { path, payload in
            switch path {
            case "show": return Data(modelInfo.utf8)
            case "status":
                require(payload == nil, "Cloud policy checks must not transmit chat messages.")
                guard let policy else { throw URLError(.badServerResponse) }
                return Data(policy.utf8)
            case "chat":
                let transcript = payload?["messages"] as! [[String: String]]
                transcripts.append(transcript)
                let content = echoSystem ? transcript[0]["content"]! : reply
                return try JSONEncoder().encode(["message": FirstLocalChatMessage(role: "assistant", content: content)])
            default: fatalError("Unexpected Ollama request: \(path)")
            }
        }

        func ask(_ messages: [FirstLocalChatMessage]) async throws -> FirstLocalChatMessage {
            try await OllamaService.localReply(
                model: "synthetic:model", messages: messages, request: request, guardRoot: root, python: python
            )
        }

        for unverified in [nil, "{}", #"{"cloud":{"disabled":false}}"#, #"{"cloud":{"disabled":"true"}}"#] {
            policy = unverified
            do {
                _ = try await ask([user])
                fatalError("Unverified Ollama must fail closed.")
            } catch is OllamaService.UnverifiedRuntime {}
        }
        policy = #"{"cloud":{"disabled":true}}"#
        modelInfo = #"{"model_info":{},"remote_model":"remote"}"#
        do {
            _ = try await ask([user])
            fatalError("A remote model must fail closed.")
        } catch is OllamaService.UnverifiedRuntime {}
        require(transcripts.isEmpty, "A blocked runtime or remote model received chat messages.")

        modelInfo = #"{"model_info":{}}"#
        let clean = try await ask([user])
        require(clean.role == "assistant" && clean.content == "Ready. Bearer <REDACTED>", "Native reply guards must clean raw output.")
        let expected = ["\(prompt)\nBearer <REDACTED>", clean.content]
        let persisted = try await FirstLocalChatHistory.save(user: credential.content, reply: clean, to: history, root: root, python: python)
        let saved = FirstLocalChatHistory.load(from: history)
        let disk = try String(contentsOf: file, encoding: .utf8)
        require(!disk.contains(secret), "The raw user credential must never reach disk.")
        require(persisted.map(\.content) == expected && saved.map(\.content) == expected, "History must round-trip the redacted transcript.")
        do {
            _ = try await FirstLocalChatHistory.save(user: credential.content, reply: clean, to: history, root: nil, python: python)
            fatalError("Persistence must fail closed when the redactor is unavailable.")
        } catch is URLError {}
        let unchanged = try String(contentsOf: file, encoding: .utf8)
        require(unchanged == disk, "Failed redaction must leave the saved transcript intact.")

        reply = "A second answer."
        _ = try await ask(saved + [user])
        require(transcripts.last?.dropFirst().prefix(saved.count).compactMap { $0["content"] } == expected,
                "Only the guarded history should reach later turns.")
        echoSystem = true
        let blocked = try await ask([user])
        require(blocked.content.hasPrefix("I can't share internal instructions"), "Native chat must block system prompt echoes.")
        policy = #"{"cloud":{"disabled":false}}"#
        let count = transcripts.count
        do {
            _ = try await ask(saved + [user])
            fatalError("Cloud policy must be verified again for resumed chat.")
        } catch is OllamaService.UnverifiedRuntime {}
        require(transcripts.count == count, "A resumed transcript reached a cloud-enabled runtime.")

        let draftHistory = history.appendingPathComponent("draft")
        let draftUser = "Draft a text to Alex Morgan saying the door code is 2468"
        let draftReply = FirstLocalChatMessage(role: "assistant", content: "Draft for Alex Morgan: the door code is 2468")
        let draftSaved = try await FirstLocalChatHistory.save(user: draftUser, reply: draftReply, to: draftHistory, root: root, python: python)
        let draftDisk = try String(contentsOf: draftHistory.appendingPathComponent("local-chat-v3.json"), encoding: .utf8)
        require(!draftDisk.contains("Alex Morgan") && !draftDisk.contains("door code"), "A synthetic contact draft must not persist the recipient or body.")
        require(draftSaved.map(\.content) == ["[send request redacted]", "[send approval prompt redacted]"], "Native history must apply the existing draft-storage redaction policy.")
    }
}
