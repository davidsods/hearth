import Foundation

@main
struct FirstLaunchChecks {
    static func require(_ condition: @autoclosure () -> Bool, _ message: String) {
        if !condition() {
            FileHandle.standardError.write(Data((message + "\n").utf8))
            exit(1)
        }
    }

    struct ReadinessStep: Decodable {
        let status: String?
        let modelInstalled: Bool?
        let expected: String
    }

    struct ContactCase: Decodable {
        let flag: String
        let contactDetails: String
        let exactSecret: String
        let apiKey: String
        let bearerToken: String
    }

    struct Fixture: Decodable {
        let contactCase: ContactCase
        let readinessCases: [[ReadinessStep]]
        let prompt: String
        let failure: String
        let progress: String
        let outcomes: [String]
    }

    static func checkLogAndTraceRedaction(_ contactDetails: String, expected: String, root: URL, python: URL) throws {
        let process = Process(), input = Pipe(), output = Pipe()
        process.executableURL = python
        process.arguments = ["-IB", "-c", """
        import sys
        sys.path.insert(0, sys.argv[1])
        from hearth_nb.secret_redaction import redact_secrets
        sys.stdout.write(redact_secrets(sys.stdin.read()))
        """, root.path]
        process.standardInput = input
        process.standardOutput = output
        try process.run()
        try input.fileHandleForWriting.write(contentsOf: Data(contactDetails.utf8))
        try input.fileHandleForWriting.close()
        let redacted = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        require(process.terminationStatus == 0 && String(decoding: redacted, as: UTF8.self) == expected,
                "The shared log and trace redactor must mask email and phone with chat contact details enabled.")
    }

    @MainActor
    static func checkReadiness(_ fixture: Fixture, defaults: UserDefaults) async {
        require(FirstLaunchView.cloudExplanation.contains("cloud features are on"),
                "Explain why local setup is blocked.")
        let guide = FirstLaunchView.cloudRecoveryGuide
        for instruction in ["running Ollama service’s server.json", "disable_ollama_cloud to true",
                            "Keep the other settings unchanged", "only when it’s idle", "Try Again"] {
            require(guide.contains(instruction), "Recovery guide is missing: \(instruction)")
        }
        let model = "synthetic:model"
        func attempt(_ flow: FirstLaunchFlow, _ step: ReadinessStep, initial: Bool = false) async {
            var sawStatus = false
            var checkedModel = false
            let request: OllamaService.LocalRequest = { path, payload in
                switch path {
                case "tags" where initial:
                    return Data(#"{"models":[]}"#.utf8)
                case "status":
                    require(payload == nil, "Status must only read cloud policy.")
                    sawStatus = true
                    guard let status = step.status else { throw URLError(.cannotConnectToHost) }
                    if status == "unsupported" { throw URLError(.badServerResponse) }
                    return Data(status.utf8)
                case "show" where step.modelInstalled != nil:
                    require(sawStatus && payload?["model"] as? String == model, "Verify cloud policy first and check the configured model.")
                    checkedModel = true
                    guard step.modelInstalled == true else { throw URLError(.badServerResponse) }
                    return Data(#"{"model_info":{}}"#.utf8)
                default:
                    fatalError("Unexpected Ollama operation during readiness: \(path)")
                }
            }
            await flow.prepare(request: request, preflight: { configuredModel in
                require(initial && configuredModel == model, "Only initial setup should run preflight for the configured model.")
                return BundledPreflightReport(supportsHearth: true, freeDiskGib: nil, downloadSizeGib: nil)
            })
            require(sawStatus, "Each attempt must fetch fresh status. Runtime: \(flow.runtime)")
            if step.modelInstalled != nil { require(checkedModel, "The installed model must be verified.") }
            let expected: FirstLaunchFlow.Runtime
            switch step.expected {
            case "cloud_enabled": expected = .cloudEnabled
            case "ready": expected = .ready(model)
            default: expected = .recoveryBlocked(step.expected)
            }
            require(flow.runtime == expected && !flow.working, "Wrong recovery state for \(step.expected).")
            flow.showConnections()
            require(flow.stage == (step.expected == "ready" ? .connections : .welcome), "Readiness changed setup incorrectly.")
            if step.expected != "ready" { flow.finish() }
            require(defaults.string(forKey: FirstLaunch.modelKey) == nil, "Readiness must not complete setup.")
        }
        let recovery = FirstLaunchFlow(defaults: defaults)
        for (index, step) in fixture.readinessCases.flatMap({ $0 }).enumerated() {
            await attempt(recovery, step, initial: index == 0)
        }
        recovery.finish()
        require(FirstLaunchFlow(defaults: defaults).stage == .chat, "Setup should persist after recovery and completion.")
        defaults.removeObject(forKey: FirstLaunch.modelKey)

        guard let alreadyLocal = fixture.readinessCases.last?.last else { fatalError("Missing local-only fixture.") }
        await attempt(FirstLaunchFlow(defaults: defaults), alreadyLocal, initial: true)

        // Transient unverified status on a normal first attempt, then a normal retry.
        let transient = FirstLaunchFlow(defaults: defaults)
        var preflightCalls = 0
        var tagCalls = 0
        let preflight: (String) -> BundledPreflightReport = { configuredModel in
            require(configuredModel == model, "Normal setup should preflight the configured model.")
            preflightCalls += 1
            return BundledPreflightReport(supportsHearth: true, freeDiskGib: nil, downloadSizeGib: nil)
        }
        let unverifiedRequest: OllamaService.LocalRequest = { path, _ in
            switch path {
            case "tags":
                tagCalls += 1
                return Data(#"{"models":[]}"#.utf8)
            case "status":
                throw URLError(.cannotConnectToHost)
            default:
                fatalError("Unexpected Ollama operation during transient unverified attempt: \(path)")
            }
        }
        await transient.prepare(request: unverifiedRequest, preflight: preflight)
        let unverifiedFailure = OllamaService.UnverifiedRuntime().localizedDescription
        require(
            transient.runtime == .failed(unverifiedFailure) && !transient.working,
            "A transient unverified status on the first attempt must stay a normal failure."
        )
        require(preflightCalls == 1 && tagCalls == 1, "The first attempt should follow normal setup.")

        let retryRequest: OllamaService.LocalRequest = { path, payload in
            switch path {
            case "tags":
                tagCalls += 1
                return Data(#"{"models":[]}"#.utf8)
            case "status":
                require(payload == nil, "Status must only read cloud policy.")
                return Data(#"{"cloud":{"disabled":true}}"#.utf8)
            case "show":
                require(payload?["model"] as? String == model, "The retry must check the configured model.")
                return Data(#"{"model_info":{}}"#.utf8)
            default:
                fatalError("Unexpected Ollama operation during normal retry: \(path)")
            }
        }
        await transient.prepare(request: retryRequest, preflight: preflight)
        require(
            transient.runtime == .ready(model) && !transient.working,
            "A normal retry after a transient unverified status should resume setup."
        )
        require(
            preflightCalls == 2 && tagCalls == 2,
            "Retry after a transient unverified status must stay on the normal setup path."
        )
        print("transient unverified first attempt followed by normal retry: ok")
    }

    @MainActor
    static func main() async throws {
        let fixture = try {
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            return try decoder.decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        }()
        let suite = "hearth-test-" + UUID().uuidString
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        require(!FirstLaunch.isActive(in: defaults), "First launch must default off.")
        defaults.set(true, forKey: FirstLaunch.flag)
        require(FirstLaunch.isActive(in: defaults), "A fresh install should enter first launch.")
        defaults.set(true, forKey: OnboardingStore.completedKey)
        require(!FirstLaunch.isActive(in: defaults), "A legacy install should keep its existing entry point.")
        defaults.removeObject(forKey: OnboardingStore.completedKey)

        await checkReadiness(fixture, defaults: defaults)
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
        await skipped.prepare(using: { _ in .ready("synthetic:model") })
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
        try await checkNativeReply(fixture.prompt, contact: fixture.contactCase)
    }

    static func checkNativeReply(_ prompt: String, contact: ContactCase) async throws {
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

        let credentials = "\(contact.exactSecret) api_key=\(contact.apiKey) Bearer \(contact.bearerToken)"
        let maskedCredentials = "<REDACTED> api_key=<REDACTED> Bearer <REDACTED>"
        let contactUser = "My contact details: \(contact.contactDetails)\n\(credentials)"
        let defaults = UserDefaults.standard
        defer { defaults.removeObject(forKey: contact.flag) }
        reply = "Your contact details: \(contact.contactDetails)\n\(credentials)"
        defaults.set(false, forKey: contact.flag)
        let disabledReply = try await ask([.init(role: "user", content: contactUser)])
        let disabledSaved = try await FirstLocalChatHistory.save(
            user: contactUser, reply: disabledReply, to: history.appendingPathComponent("disabled"), root: root, python: python
        )
        let maskedContact = "<REDACTED_EMAIL> <REDACTED_PHONE>"
        require(disabledSaved.map(\.content) == [
            "My contact details: \(maskedContact)\n\(maskedCredentials)",
            "Your contact details: \(maskedContact)\n\(maskedCredentials)"
        ], "Explicitly disabled contact details must mask contact details and credentials in both roles.")

        defaults.set(true, forKey: contact.flag)
        try checkLogAndTraceRedaction(contact.contactDetails, expected: maskedContact, root: root, python: python)
        let contactReply = try await ask([.init(role: "user", content: contactUser)])
        let expected = [
            "My contact details: \(contact.contactDetails)\n\(maskedCredentials)",
            "Your contact details: \(contact.contactDetails)\n\(maskedCredentials)"
        ]
        require(contactReply.role == "assistant" && contactReply.content == expected[1],
                "Opted-in native replies must keep both contact details and mask all credentials.")
        let persisted = try await FirstLocalChatHistory.save(user: contactUser, reply: contactReply, to: history, root: root, python: python)
        let saved = FirstLocalChatHistory.load(from: history)
        for transcript in [persisted, saved] {
            require(transcript.map(\.role) == ["user", "assistant"] && transcript.map(\.content) == expected,
                    "Displayed and reopened chat must keep contact details and mask all credentials in both roles.")
        }

        let disk = try Data(contentsOf: file)
        for credential in [contact.exactSecret, contact.apiKey, contact.bearerToken] {
            require(disk.range(of: Data(credential.utf8)) == nil, "Raw chat credentials must never reach disk.")
        }
        // A missing root fails immediately. A nonexistent bundle fails in the guard subprocess.
        let unavailableRoot = history.appendingPathComponent("missing-guards", isDirectory: true)
        for failedRoot in [nil, unavailableRoot] {
            do {
                _ = try await FirstLocalChatHistory.save(user: contactUser, reply: contactReply, to: history, root: failedRoot, python: python)
                fatalError("Persistence must fail closed when the redactor is unavailable.")
            } catch let error as URLError {
                require(error.code == .cannotDecodeContentData, "An unavailable redactor must surface a guard error.")
            }
            let unchanged = try Data(contentsOf: file)
            require(unchanged == disk, "Failed redaction must leave the saved transcript intact.")
        }

        reply = "A second answer."
        _ = try await ask(saved + [user])
        let context = zip(["user", "assistant"], expected).map { ["role": $0.0, "content": $0.1] }
        require(transcripts.last.map { Array($0.dropFirst().prefix(saved.count)) } == context,
                "Both guarded messages should reach the next turn with their contact details.")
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
        let draftUser = "Draft a text to Alex Morgan saying the door code is 2468. \(contact.contactDetails)"
        let draftReply = FirstLocalChatMessage(role: "assistant", content: "Draft for Alex Morgan: the door code is 2468")
        let draftSaved = try await FirstLocalChatHistory.save(user: draftUser, reply: draftReply, to: draftHistory, root: root, python: python)
        let draftDisk = try String(contentsOf: draftHistory.appendingPathComponent("local-chat-v3.json"), encoding: .utf8)
        require(!draftDisk.contains("Alex Morgan") && !draftDisk.contains("door code"), "A synthetic contact draft must not persist the recipient or body.")
        require(draftSaved.map(\.content) == ["[send request redacted]", "[send approval prompt redacted]"], "Native history must apply the existing draft-storage redaction policy.")
    }
}
