import AppKit
import Combine
import SwiftUI

private struct Fixture: Decodable {
    let messages: [String]
    let replyPrefix: String
    let history: [FirstLocalChatMessage]
}

@main struct WorkspaceChecks {
    @MainActor static func main() {
        if CommandLine.arguments.dropFirst().first == "ui" { WorkspaceTestHost.main() }
        Task {
            do { try await runChecks(); exit(0) }
            catch { fputs("\(error)\n", stderr); exit(1) }
        }
        if ["reopen", "connect-offer", "privacy-history", "activity", "day-one-ideas", "app-lock-setting", "settings-appearance", "delete-confirmation"].contains(CommandLine.arguments.dropFirst().first ?? "") {
            NSApplication.shared.setActivationPolicy(.accessory)
            NSApplication.shared.run()
        }
        dispatchMain()
    }

    @MainActor private static func runChecks() async throws {
        let arguments = Array(CommandLine.arguments.dropFirst())
        if arguments[0] == "delete-confirmation" {
            try await checkDeleteConfirmation(arguments)
            return
        }
        if arguments[0] == "sidebar-icon" {
            checkSidebarIcon(arguments)
            return
        }
        if arguments[0] == "model-loading" {
            try await checkModelLoading(arguments)
            return
        }
        if arguments[0] == "one-turn-preview" {
            try await checkOneTurnPreview(arguments)
            return
        }
        if arguments[0] == "recovery" {
            try await checkRecovery(arguments)
            return
        }
        if arguments[0] == "index-clear" {
            try await checkIndexClear(URL(fileURLWithPath: arguments[1]), sandboxAvailable: arguments[2] == "0")
            return
        }
        if arguments[0] == "first-launch" {
            await checkFirstLaunch(workspaceEnabled: arguments[1] == "on")
            return
        }
        if arguments[0] == "early-meeting" {
            try await checkEarlyMeeting(arguments)
            return
        }
        if arguments[0] == "typed-weekday-reminder" {
            try await checkTypedWeekdayReminder(arguments)
            return
        }
        if arguments[0] == "weekday-reminder" {
            try await checkWeekdayReminder(arguments)
            return
        }
        if arguments[0] == "contact-details" {
            try await checkContactDetails(arguments)
            return
        }
        if arguments[0] == "mac-chat-context" {
            try await checkMacChatContext(arguments)
            return
        }
        if arguments[0] == "experience" {
            try await checkExperience(arguments)
            return
        }
        if arguments[0] == "debug-browser-status" {
            let support = URL(fileURLWithPath: arguments[1], isDirectory: true)
            let content = await MacDebugContent.load(support: support, status: { _, _ in .pending }) {
                FileHandle.standardInput.readDataToEndOfFile()
            }
            print(content.lines(.runtime).joined(separator: "\n"))
            return
        }
        if arguments[0] == "browser-install" {
            try await checkBrowserInstall(arguments)
            return
        }
        if arguments[0] == "debug" {
            try await checkDebug(arguments)
            return
        }
        if arguments[0] == "activity" {
            try await checkActivity(arguments)
            return
        }
        if arguments[0] == "privacy-history" {
            try await checkPrivacyHistory(arguments)
            return
        }
        if arguments[0] == "day-one-ideas" {
            try await checkDayOneIdeas(arguments)
            return
        }
        if arguments[0] == "connect-offer" {
            try await checkConnectOffer(arguments)
            return
        }
        let config = URL(fileURLWithPath: arguments[1])
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: config))
        let store = makeStore(fixture, arguments: arguments)
        switch arguments[0] {
        case "settings-appearance":
            await checkSettingsAppearance(store)
        case "telegram-link":
            try await checkTelegramLink(store, fixture: fixture)
        case "seed":
            await seed(store, fixture: fixture)
            checkPalette()
        case "reopen":
            await checkLaunchLock(store, fixture: fixture, arguments: arguments)
        case "app-lock-setting":
            await checkAppLockSetting(store, fixture: fixture, phase: arguments[5])
        case "unreadable":
            store.load()
            precondition(store.chats.count == 1)
            let chat = store.chats[0]
            store.setDraft("Synthetic draft", in: chat.id)
            precondition(!chat.readable && chat.error != nil && !store.chats[0].canSend)
        default:
            fatalError("Unknown check")
        }
    }

    // SwiftUI's accessibility nodes expose AppKit selectors without formal protocol conformance.
    @MainActor private static func attribute(_ node: NSObject, _ selector: String) -> Any? {
        let method = NSSelectorFromString(selector)
        guard node.responds(to: method) else { return nil }
        return node.perform(method)?.takeUnretainedValue()
    }
    @MainActor private static func descendants(_ node: NSObject) -> [NSObject] {
        let children = attribute(node, "accessibilityChildren") as? [NSObject] ?? []
        return [node] + children.flatMap(descendants)
    }
    @MainActor private static func checkActivity(_ args: [String]) async throws {
        struct Scenario: Decodable {
            let spoken, hidden: [String]
            let repairPath: String?
            let afterRetry, settings: [String]?
            let checkHeading: Bool?
        }
        let fixture = try JSONDecoder().decode(Scenario.self, from: Data(contentsOf: URL(fileURLWithPath: args[2])))
        NSTimeZone.default = TimeZone(secondsFromGMT: -8 * 3600)!
        let store = WorkspaceChats(support: URL(fileURLWithPath: args[1], isDirectory: true),
                                   reply: { _ in fatalError("No reply expected") }, guardRoot: nil,
                                   runtime: .init(enabled: { false }))
        let journal = HearthPaths(support: store.support).nbDataDirectory.appendingPathComponent("hearth.db")
        let unreadableJournal = fixture.repairPath == nil ? nil : try Data(contentsOf: journal)
        let suite = "hearth.activity-fixture.\(UUID().uuidString)"
        let preferences = UserDefaults(suiteName: suite)!
        defer { preferences.removePersistentDomain(forName: suite) }
        func panel() -> NSPanel {
            let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                                 styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            window.ignoresMouseEvents = true
            return window
        }
        NSApplication.shared.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        let navigation = SettingsNavigation()
        let window = panel()
        window.contentView = NSHostingView(rootView: MacWorkspace(store: store, navigation: navigation)
            .defaultAppStorage(preferences))
        let settings = panel()
        // Supply the Settings window at the presentation boundary, with the real Settings view.
        let presentation = NotificationCenter.default.publisher(for: .hearthOpenSettings).sink { _ in
            settings.contentView = NSHostingView(rootView: HearthSettingsView(navigation: navigation)
                .environmentObject(AppState()).defaultAppStorage(preferences))
            settings.orderFront(nil)
        }
        window.orderFront(nil)
        defer {
            presentation.cancel()
            settings.close()
            window.close()
        }

        func nodes(in panel: NSPanel) -> [NSObject] {
            guard let view = panel.contentView else { return [] }
            view.layoutSubtreeIfNeeded()
            return descendants(view)
        }
        func labels(_ node: NSObject) -> [String] {
            ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
                (attribute(node, $0) as? String)?
                    .replacingOccurrences(of: "\u{202F}", with: " ")
                    .replacingOccurrences(of: "\u{00A0}", with: " ")
            }
        }
        func press(_ title: String) async {
            let action = NSSelectorFromString("accessibilityPerformPress")
            let deadline = ContinuousClock.now + .seconds(4)
            repeat {
                if let button = nodes(in: window).first(where: {
                    attribute($0, "accessibilityRole") as? String == "AXButton" && labels($0).contains(title)
                }), button.responds(to: action) {
                    _ = button.perform(action)
                    return
                }
                await Task.yield()
            } while ContinuousClock.now < deadline
            preconditionFailure("Missing button: \(title)")
        }
        func waitFor(_ expected: [String], in panel: NSPanel) async {
            let deadline = ContinuousClock.now + .seconds(4)
            var spoken: [String]
            repeat {
                spoken = nodes(in: panel).flatMap(labels)
                var remaining = spoken[...]
                if expected.allSatisfy({ text in
                    guard let index = remaining.firstIndex(of: text) else { return false }
                    remaining = remaining.suffix(from: index + 1)
                    return true
                }) {
                    precondition(!fixture.hidden.contains { spoken.joined(separator: " ").contains($0) })
                    return
                }
                await Task.yield()
            } while ContinuousClock.now < deadline
            preconditionFailure("Missing or out-of-order content \(expected) in \(spoken)")
        }
        await press("Activity")
        await waitFor(fixture.spoken, in: window)
        if fixture.checkHeading == true {
            precondition(nodes(in: window).contains {
                labels($0).contains("Activity") && attribute($0, "accessibilityRole") as? String == "AXHeading"
            }, "Activity title is missing its accessibility heading")
        }
        if let repairPath = fixture.repairPath, let afterRetry = fixture.afterRetry {
            let currentJournal = try Data(contentsOf: journal)
            precondition(currentJournal == unreadableJournal, "Opening Activity changed the unreadable journal")
            try FileManager.default.removeItem(at: journal)
            try FileManager.default.moveItem(at: URL(fileURLWithPath: repairPath), to: journal)
            await press("Retry")
            await waitFor(afterRetry, in: window)
        }
        if let titles = fixture.settings {
            await press(titles[0])
            await waitFor(Array(titles.dropFirst()), in: settings)
        }
    }

    @MainActor private static func checkPrivacyHistory(_ args: [String]) async throws {
        struct Scenario: Decodable {
            let spoken, hidden: [String]
            let checkUnreadable: Bool?
        }
        let fixture = try JSONDecoder().decode(Scenario.self, from: Data(contentsOf: URL(fileURLWithPath: args[3])))
        let support = URL(fileURLWithPath: args[1], isDirectory: true)
        let log = URL(fileURLWithPath: args[2])
        let original = try Data(contentsOf: log)
        NSTimeZone.default = TimeZone(secondsFromGMT: -8 * 3600)!
        let preference = "hearth.macWorkspace.whatLeftYourMac.enabled"
        let title = "What left your Mac"
        let suite = "hearth.privacy-fixture.\(UUID().uuidString)"
        let preferences = UserDefaults(suiteName: suite)!
        defer { preferences.removePersistentDomain(forName: suite) }
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("No reply expected") },
                                   guardRoot: nil, runtime: .init(enabled: { false }))
        let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                             styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        window.ignoresMouseEvents = true
        NSApplication.shared.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        let host = NSHostingView(rootView: MacWorkspace(store: store).defaultAppStorage(preferences))
        window.contentView = host
        window.orderFront(nil)
        defer { window.orderOut(nil); window.contentView = nil }

        func nodes() -> [NSObject] {
            host.layoutSubtreeIfNeeded()
            return descendants(host)
        }
        func labels(_ node: NSObject) -> [String] {
            ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
                (attribute(node, $0) as? String)?.replacingOccurrences(of: "\u{202F}", with: " ")
                    .replacingOccurrences(of: "\u{00A0}", with: " ")
            }
        }
        func waitFor(_ required: [String], excluding excluded: [String] = []) async -> [String] {
            let deadline = ContinuousClock.now + .seconds(4)
            var spoken: [String]
            repeat {
                spoken = nodes().flatMap(labels)
                if required.allSatisfy(spoken.contains), !excluded.contains(where: spoken.contains) { return spoken }
                await Task.yield()
            } while ContinuousClock.now < deadline
            fatalError("Missing spoken content \(required) in \(spoken)")
        }
        func press(_ title: String) {
            let action = NSSelectorFromString("accessibilityPerformPress")
            guard let button = nodes().first(where: {
                attribute($0, "accessibilityRole") as? String == "AXButton" && labels($0).contains(title)
            }), button.responds(to: action) else { preconditionFailure("Missing action: \(title)") }
            _ = button.perform(action)
        }

        let initial = await waitFor(["Connections"])
        precondition(!initial.contains(title))
        preferences.set(true, forKey: preference)
        _ = await waitFor([title])
        press(title)
        let spoken = await waitFor(fixture.spoken)
        let positions = fixture.spoken.map { spoken.firstIndex(of: $0)! }
        precondition(positions == positions.sorted(), "Privacy history is out of order: \(spoken)")
        precondition(!fixture.hidden.contains { spoken.joined(separator: " ").contains($0) })
        let after = try Data(contentsOf: log)
        precondition(after == original, "Reading the privacy history changed the log")

        press("Connections")
        _ = await waitFor(["Connections"], excluding: fixture.spoken)
        try Data().write(to: log)
        press(title)
        _ = await waitFor(["Nothing has left your Mac yet."])
        let empty = try Data(contentsOf: log)
        precondition(empty.isEmpty, "Reading the empty log changed it")

        press("Connections")
        _ = await waitFor(["Connections"], excluding: ["Nothing has left your Mac yet."])
        try FileManager.default.removeItem(at: log)
        press(title)
        _ = await waitFor(["Privacy history is unavailable."])
        precondition(!FileManager.default.fileExists(atPath: log.path))

        if fixture.checkUnreadable == true {
            press("Connections")
            _ = await waitFor(["Connections"], excluding: ["Privacy history is unavailable."])
            try original.write(to: log)
            let files = FileManager.default
            let permissions = try files.attributesOfItem(atPath: log.path)[.posixPermissions]!
            try files.setAttributes([.posixPermissions: 0], ofItemAtPath: log.path)
            defer { try? files.setAttributes([.posixPermissions: permissions], ofItemAtPath: log.path) }
            precondition(!files.isReadableFile(atPath: log.path), "Fixture must deny read access")
            press(title)
            let unavailable = await waitFor(["Privacy history is unavailable."])
            let spoken = unavailable.joined(separator: " ")
            precondition(!spoken.contains(log.path) && !spoken.contains("PermissionError"))
            precondition(!fixture.hidden.contains(where: spoken.contains))
            let after = try files.attributesOfItem(atPath: log.path)
            precondition(after[.posixPermissions] as? Int == 0)
            try files.setAttributes([.posixPermissions: permissions], ofItemAtPath: log.path)
            let restored = try Data(contentsOf: log)
            precondition(restored == original, "Reading the unreadable log changed it")
        }
        preferences.removeObject(forKey: preference)
        _ = await waitFor(["Connections"], excluding: [title, "Privacy history is unavailable."])
    }

    @MainActor private static func checkDayOneIdeas(_ args: [String]) async throws {
        let support = URL(fileURLWithPath: args[1], isDirectory: true)
        let mail = try JSONDecoder().decode([String: String].self, from: Data(args[5].utf8))
        let project = mail.first { $0.value == "Projects" }!.key
        let archive = mail.first { $0.value == "Archive" }!.key
        let outside = mail.first { $0.value == "INBOX" }!.key
        func path(_ name: String) -> URL { support.appendingPathComponent(name) }
        let store = WorkspaceChats(
            support: support, reply: { _ in preconditionFailure("Choosing an idea sent a message") },
            guardRoot: URL(fileURLWithPath: args[2]), python: URL(fileURLWithPath: args[3]),
            runtime: .init(enabled: { false })
        )
        let original = store.create()!, other = store.create()!
        let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                             styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        window.ignoresMouseEvents = true
        NSApplication.shared.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        defer { window.orderOut(nil); window.contentView = nil }

        func nodes() -> [NSObject] {
            guard let host = window.contentView else { return [] }
            host.layoutSubtreeIfNeeded()
            return descendants(host)
        }
        func labels(_ node: NSObject) -> [String] {
            ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
                attribute(node, $0) as? String
            }
        }
        func review(_ subject: String) -> String { "Review the email “\(subject)”" }
        func visible(_ text: String) -> Bool { nodes().contains { labels($0).contains(text) } }
        func waitFor(_ description: String, _ predicate: () -> Bool) async {
            let deadline = ContinuousClock.now + .seconds(6)
            while !predicate() {
                precondition(ContinuousClock.now < deadline,
                             "Missing \(description) in workspace: \(nodes().flatMap(labels))")
                await Task.yield()
            }
        }
        func show() async {
            window.contentView = NSHostingView(rootView: MacWorkspace(store: store))
            store.open(chat: original.lastPathComponent, update: "")
            window.orderFront(nil)
            window.display()
            await waitFor("chat composer") { visible("Send") }
        }
        func select(_ box: String?) throws {
            try ConnectionScopes(email: box.map { .init(account: "test", label: $0, path: [$0]) }).save(in: support)
        }
        func configure(_ value: String?) throws {
            let flags = """
                HEARTH_NB_MAC_CHECKS_ENABLED=1
                HEARTH_NB_CONNECTION_SCOPES=1
                HEARTH_OLLAMA_BASE_URL=http://127.0.0.1:11434/v1

                """ + (value.map { "\(args[4])=\($0)\n" } ?? "")
            try flags.write(to: path(".env"), atomically: true, encoding: .utf8)
        }
        func chat(_ id: URL) -> WorkspaceChats.Chat { store.chats.first { $0.id == id }! }

        try select("Projects")
        for value in [nil, "0"] as [String?] {
            try configure(value)
            await show()
            precondition(!visible(review(project)) && !FileManager.default.fileExists(atPath: path("reads").path))
        }
        try configure("1")
        try select(nil)
        await show()
        precondition(!visible(review(project)) && !FileManager.default.fileExists(atPath: path("reads").path))

        try select("Projects")
        await show()
        await waitFor("selected mailbox idea") { visible(review(project)) }
        precondition(!visible(review(outside)) && !visible(review(archive)))
        let button = nodes().first { labels($0).contains(review(project)) }!
        let press = NSSelectorFromString("accessibilityPerformPress")
        store.setDraft("Keep this draft", in: original)
        _ = button.perform(press)
        precondition(chat(original).draft == "Keep this draft")
        store.setDraft("", in: original)
        let draft = "Summarize the email with subject “\(project)”."
        await waitFor("idea in composer") {
            if chat(original).draft.isEmpty {
                _ = nodes().first { labels($0).contains(review(project)) }?.perform(press)
            }
            return visible(draft)
        }
        let saved = try FirstLocalChatHistory.read(from: original)
        precondition(chat(original).draft == draft && chat(original).messages.isEmpty && saved.isEmpty)

        // Hold a real helper response in the Mail fixture while changing chat and mailbox.
        try Data().write(to: path("hold"))
        await show()
        await waitFor("Mail read in progress") { FileManager.default.fileExists(atPath: path("pending").path) }
        store.open(chat: other.lastPathComponent, update: "")
        try select("Archive")
        let gate = try FileHandle(forWritingTo: path("release"))
        try gate.write(contentsOf: Data([1]))
        try gate.close()
        await waitFor("new mailbox idea") { visible(review(archive)) }
        precondition(FileManager.default.fileExists(atPath: path("released").path))
        precondition(!visible(review(project)) && !visible(review(outside)) && chat(other).draft.isEmpty)
    }

    @MainActor private static func checkConnectOffer(_ args: [String]) async throws {
        struct Scenario: Decodable {
            let prompt: String
            let buttons: [String]
            let reply: String
            let savedEmail: Bool?
        }
        let scenarios = try JSONDecoder().decode([Scenario].self, from: Data(contentsOf: URL(fileURLWithPath: args[4])))
        let weekly = scenarios[0]
        let support = URL(fileURLWithPath: args[1], isDirectory: true)
        DaemonManager.launchctlRunner = FakeLaunchctlRunner()
        let store = WorkspaceChats(
            support: support,
            reply: { _ in .init(role: "assistant", content: "Ordinary local reply.") },
            guardRoot: URL(fileURLWithPath: args[2], isDirectory: true),
            python: URL(fileURLWithPath: args[3]),
            runtime: .init(enabled: { false })
        )
        store.load()
        let original = store.activeChats.first?.id ?? store.create()!
        let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                             styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        window.ignoresMouseEvents = true
        NSApplication.shared.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        defer { window.orderOut(nil); window.contentView = nil }

        func nodes() -> [NSObject] {
            guard let host = window.contentView else { return [] }
            host.layoutSubtreeIfNeeded()
            return descendants(host)
        }

        func accessibleText(of node: NSObject) -> [String] {
            ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
                attribute(node, $0) as? String
            }
        }

        func waitFor(_ required: Set<String>, excluding: Set<String> = []) async -> [String] {
            let deadline = ContinuousClock.now + .seconds(4)
            var labels: [String]
            repeat {
                labels = nodes().flatMap { accessibleText(of: $0) }
                if required.isSubset(of: Set(labels)), excluding.isDisjoint(with: labels) { return labels }
                await Task.yield()
            } while ContinuousClock.now < deadline
            fatalError("Missing \(required.subtracting(labels).sorted()) in workspace: \(labels)")
        }

        func show(_ id: URL) {
            window.contentView = NSHostingView(rootView: MacWorkspace(store: store, connectionStatus: { _, request in
                precondition(!request, "Opening Connections requested permission")
                return .pending
            }))
            store.open(chat: id.lastPathComponent, update: "")
            window.orderFront(nil)
            window.display()
        }

        let skip = "Skip for now"
        let allButtons: Set<String> = ["Connect Email", "Connect Calendar", "Connect Files"]
        let scopeFile = ConnectionScopes.file(in: support)
        func saveScope(for scenario: Scenario) throws {
            guard scenario.savedEmail == true else { return }
            var scopes = ConnectionScopes()
            scopes.email = .init(account: "synthetic", label: "Fixture", path: ["Inbox"])
            try scopes.save(in: support)
        }

        func turn(_ scenario: Scenario, in id: URL, offered: Bool = true) async throws {
            store.setDraft(scenario.prompt, in: id)
            let sent = await store.send(in: id)
            precondition(sent, "Chat did not accept the request")
            let saved = try FirstLocalChatHistory.read(from: id)
            let reply = offered ? scenario.reply : "Ordinary local reply."
            precondition(saved.suffix(2).map(\.content) == [scenario.prompt, reply],
                         "Wrong saved reply for \(scenario.prompt): \(saved.last?.content ?? "<empty>")")
            let expectedButtons = offered ? Set(scenario.buttons) : []
            let expectedItems = expectedButtons.union(["Hearth, " + reply]).union(offered ? [skip] : [])
            let excludedItems = allButtons.subtracting(expectedButtons).union(offered ? [] : [skip])
            _ = await waitFor(expectedItems, excluding: excludedItems)
        }

        func press(_ label: String) {
            let action = NSSelectorFromString("accessibilityPerformPress")
            guard let button = nodes().first(where: {
                attribute($0, "accessibilityRole") as? String == "AXButton" && accessibleText(of: $0).contains(label)
            }), button.responds(to: action) else { preconditionFailure("Missing action: \(label)") }
            _ = button.perform(action)
        }

        show(original)
        switch args[5] {
        case "first-skip", "second-skip":
            try await turn(weekly, in: original)
            press(skip)
            _ = await waitFor(["Hearth, " + weekly.reply], excluding: allButtons.union([skip]))
        case "relaunch":
            try await turn(weekly, in: original, offered: false)
            let separate = store.create()!
            show(separate)
            try await turn(weekly, in: separate)
            for scenario in scenarios.dropFirst() {
                try saveScope(for: scenario)
                let id = store.create()!
                show(id)
                try await turn(scenario, in: id)
                let before = try? Data(contentsOf: scopeFile)
                let button = scenario.buttons[0]
                press(button)
                let sources: Set<String> = ["Email", "Calendar", "Files"]
                let labels = await waitFor(sources.union(["Hearth’s engine isn’t running.", "Retry"]))
                precondition(labels.first(where: sources.contains) == String(button.dropFirst("Connect ".count)),
                             "Connections did not open at \(button)")
                let after = try? Data(contentsOf: scopeFile)
                precondition(before == after, "Opening Connections changed saved access")
            }
        case "natural-phrasing":
            for scenario in scenarios {
                try saveScope(for: scenario)
                let id = store.create()!
                show(id)
                try await turn(scenario, in: id, offered: !scenario.buttons.isEmpty)
            }
        default:
            fatalError("Unexpected test phase")
        }
    }

    @MainActor private static func checkSidebarIcon(_ arguments: [String]) {
        let support = URL(fileURLWithPath: arguments[1], isDirectory: true)
        let flag = arguments[2]
        let title = arguments[3]
        let side = Int(arguments[4])!
        let scale = Int(arguments[5])!
        let app = NSApplication.shared
        // Ask AppKit to materialize SwiftUI's accessibility nodes for this isolated process.
        app.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        let store = WorkspaceChats(support: support, reply: { _ in
            fatalError("Rendering the sidebar must not send a chat")
        }, runtime: .init(enabled: { false }))

        func render(checkPixels: (NSBitmapImageRep) -> Void) {
            let workspace = MacWorkspace(store: store).frame(width: 660, height: 420)
            let renderer = ImageRenderer(content: workspace)
            renderer.scale = CGFloat(scale)
            checkPixels(NSBitmapImageRep(cgImage: renderer.cgImage!))

            let host = NSHostingView(rootView: workspace)
            let window = NSWindow(contentRect: NSRect(x: -10000, y: 0, width: 660, height: 420),
                                  styleMask: [.borderless], backing: .buffered, defer: false)
            window.contentView = host
            window.orderFront(nil)
            defer { window.orderOut(nil) }
            window.display()
            host.layoutSubtreeIfNeeded()

            guard let sidebar = descendants(host).first(where: {
                attribute($0, "accessibilityIdentifier") as? String == "workspace-sidebar"
            }) else {
                preconditionFailure("The accessibility tree must contain the chat sidebar")
            }
            let elements = descendants(sidebar)
            let header = elements.filter {
                attribute($0, "accessibilityLabel") as? String == title ||
                    attribute($0, "accessibilityValue") as? String == title
            }
            precondition(header.count == 1, "VoiceOver must expose Hearth once")
            precondition(!elements.contains { attribute($0, "accessibilityRole") as? String == "AXImage" },
                         "The sidebar mark must be decorative")
        }

        precondition(UserDefaults.standard.object(forKey: flag) == nil, "Use a fresh defaults profile")
        // Sample the icon column within the header, away from its text and the New Chat row.
        let inset = 14 * scale
        let headerRows = (14 * scale)..<(40 * scale)
        let iconColumns = inset..<(inset + side * scale)
        var defaultHeader: NSBitmapImageRep?
        render { defaultHeader = $0 }

        UserDefaults.standard.register(defaults: [flag: false])
        render { off in
            let background = off.colorAt(x: inset - 1, y: headerRows.lowerBound)
            precondition(headerRows.allSatisfy { y in
                iconColumns.allSatisfy { x in off.colorAt(x: x, y: y) == background }
            }, "Disabling the sidebar icon must reserve a blank icon slot")

            let on = defaultHeader!
            var changedRows = Set<Int>()
            var colors = Set<NSColor>()
            for y in headerRows {
                for x in 0..<(206 * scale) where on.colorAt(x: x, y: y) != off.colorAt(x: x, y: y) {
                    precondition(iconColumns.contains(x), "The title and surrounding header must stay in place")
                    changedRows.insert(y)
                    colors.insert(on.colorAt(x: x, y: y)!)
                }
            }
            precondition(colors.count > 16 && changedRows.count <= side * scale &&
                         changedRows.count >= side * scale / 2,
                         "The bundled multicolor icon must render inside the 15-point slot at 2x")
        }
    }

    @MainActor private static func checkBrowserInstall(_ arguments: [String]) async throws {
        let support = URL(fileURLWithPath: arguments[1], isDirectory: true)
        let cache = URL(fileURLWithPath: arguments[2], isDirectory: true)
        let offlineCheck = cache.appendingPathComponent("offline-check")
        let attempts = cache.appendingPathComponent("attempts")
        let appBundle = URL(fileURLWithPath: arguments[8], isDirectory: true)
        let browser = MacBrowserInstallation(daemon: DaemonManager(paths: HearthPaths(support: support, appBundleURL: appBundle)))
        let store = WorkspaceChats(
            support: support, reply: { _ in .init(role: "assistant", content: arguments[6]) },
            guardRoot: URL(fileURLWithPath: arguments[3]), python: URL(fileURLWithPath: arguments[4]),
            runtime: .init(enabled: { false }))
        precondition(!MacBrowserInstallation.enabled)
        UserDefaults.standard.register(defaults: [MacBrowserInstallation.flag: true])

        await browser.refresh()
        precondition(browser.state.status == "Not installed", browser.state.status)
        precondition(browser.state.action == "Install Hearth Browser", browser.state.action ?? "Missing install button")
        precondition(browser.state.downloadSize == "Approximate download size: \(arguments[7]) MB")
        precondition(FileManager.default.fileExists(atPath: offlineCheck.path))
        UserDefaults.standard.register(defaults: [MacBrowserInstallation.flag: false])
        await browser.install()
        precondition(browser.state.status == "Not installed")
        UserDefaults.standard.register(defaults: [MacBrowserInstallation.flag: true])
        let chat = store.create()!
        store.setDraft(arguments[5], in: chat)
        await store.send(in: chat)
        store.load()
        precondition(store.chats.first?.messages.map(\.content) == [arguments[5], arguments[6]])
        precondition(!FileManager.default.fileExists(atPath: attempts.path))

        let firstClick = Task { await browser.install() }
        let deadline = ContinuousClock.now + .seconds(5)
        while browser.state == .missing && ContinuousClock.now < deadline { await Task.yield() }
        precondition(browser.state.status == "Installing…" && browser.state.action == nil)
        await browser.refresh() // Reopening Connections while the download runs.
        precondition(browser.state == .installing)
        await browser.install() // A second window cannot start another download.
        await firstClick.value
        precondition(browser.state.status.contains("Check your connection and try again"))
        precondition(browser.state.action == "Retry")
        let firstAttempt = try String(contentsOf: attempts, encoding: .utf8)
        precondition(firstAttempt == "download\n")
        precondition(!FileManager.default.fileExists(atPath: cache.appendingPathComponent("chromium").path))

        await browser.refresh()
        precondition(browser.state.action == "Retry")
        try FileManager.default.removeItem(at: offlineCheck)
        await browser.install()
        precondition(browser.state.status == "Installed", browser.state.status)
        precondition(browser.state.action == nil)
        precondition(browser.state.downloadSize == nil)
        precondition(FileManager.default.fileExists(atPath: offlineCheck.path))
        await browser.refresh()
        precondition(browser.state.status == "Installed")
    }

    @MainActor private static func checkModelLoading(_ arguments: [String]) async throws {
        struct Scenario: Decodable {
            let state, prompt, reply: String
        }
        let scenarios = try JSONDecoder().decode([Scenario].self, from: Data(contentsOf: URL(fileURLWithPath: arguments[1])))
        let support = URL(fileURLWithPath: arguments[2], isDirectory: true)
        let root = URL(fileURLWithPath: arguments[3], isDirectory: true)
        let python = URL(fileURLWithPath: arguments[4])
        let model = "synthetic-model"
        let status = "Getting Hearth's AI ready…"
        UserDefaults.standard.set(model, forKey: FirstLaunch.modelKey)
        UserDefaults.standard.set(true, forKey: "hearth.macChatPendingMessage.enabled")
        UserDefaults.standard.set(true, forKey: WorkspaceChats.stopReplyFlag)

        for scenario in scenarios {
            let profile = support.appendingPathComponent(scenario.state)
            let cold = scenario.state != "warm"
            let fails = scenario.state == "load-failure"
            var running = !cold
            var checkedBeforeSend = false
            var enteredChat = false
            var cancel = false
            var duringChat: (@MainActor () async -> Void)?
            let store = WorkspaceChats(support: profile, guardRoot: root, python: python,
                                       runtime: .init(enabled: { false }), localRequest: { path, payload in
                switch path {
                case "show": return Data(#"{"model_info":{}}"#.utf8)
                case "status": return Data(#"{"cloud":{"disabled":true}}"#.utf8)
                case "ps":
                    precondition(payload == nil, "Load state must use GET")
                    if !enteredChat { checkedBeforeSend = true }
                    let name = running ? model + ":latest" : "other-synthetic-model:latest"
                    return try JSONEncoder().encode(["models": [["name": name, "model": name]]])
                case "chat":
                    precondition(payload?["model"] as? String == model)
                    enteredChat = true
                    await duringChat?()
                    if fails { throw URLError(.badServerResponse) }
                    return try JSONEncoder().encode(["message": FirstLocalChatMessage(role: "assistant", content: scenario.reply)])
                default: fatalError("Unexpected Ollama request: \(path)")
                }
            })
            let chat = store.create()!, other = store.create()!
            let draft = "  " + scenario.prompt + "  "
            duringChat = {
                precondition(checkedBeforeSend, "The turn reached Ollama without checking the model's load state")
                precondition(store.chats[0].modelLoadingStatus == (cold ? status : nil),
                             "The sending chat did not show the expected loading status")
                precondition(store.chats[1].id == other && store.chats[1].modelLoadingStatus == nil)
                if cancel {
                    store.stopText(in: chat, task: store.chats[0].pendingText!)
                    precondition(store.chats[0].modelLoadingStatus == nil && store.chats[0].draft == draft)
                } else if cold && !fails {
                    running = true
                    let deadline = ContinuousClock.now + .seconds(4)
                    while store.chats[0].modelLoadingStatus != nil && ContinuousClock.now < deadline {
                        await Task.yield()
                    }
                    precondition(store.chats[0].modelLoadingStatus == nil && store.chats[0].sending,
                                 "Loading status must clear while the reply is still running")
                }
            }
            if scenario.state == "cold" {
                cancel = true
                store.setDraft(draft, in: chat)
                let sent = await store.send(in: chat)
                precondition(!sent && store.chats[0].draft == draft && store.chats[0].canSend)
                let cancelledHistory = try FirstLocalChatHistory.read(from: chat)
                precondition(cancelledHistory.isEmpty)
                cancel = false
                enteredChat = false
                checkedBeforeSend = false
            }
            store.setDraft(draft, in: chat)
            let sent = await store.send(in: chat)
            duringChat = nil
            precondition(sent && enteredChat && store.chats[0].modelLoadingStatus == nil)
            let saved = try FirstLocalChatHistory.read(from: chat)
            if fails {
                precondition(store.chats[0].sendIssue?.rawValue == "Hearth couldn’t finish this turn. Try again.")
                precondition(store.chats[0].draft == draft && store.chats[0].canSend)
                precondition(store.chats[0].messages.isEmpty && saved.isEmpty)
            } else {
                precondition(store.chats[0].draft.isEmpty && store.chats[0].sendIssue == nil)
                precondition(store.chats[0].messages.map(\.content) == [scenario.prompt, scenario.reply])
                precondition(saved.map(\.content) == [scenario.prompt, scenario.reply])
            }
        }
    }

    @MainActor private static func checkOneTurnPreview(_ arguments: [String]) async throws {
        struct Scenario: Decodable {
            let prompt, preview, other_prompt, local_reply, check_reply, retry_message: String
            let mail_scope: ConnectionScopes.Mailbox
        }
        let fixture = try JSONDecoder().decode(Scenario.self, from: Data(contentsOf: URL(fileURLWithPath: arguments[1])))
        let support = URL(fileURLWithPath: arguments[2], isDirectory: true)
        let root = URL(fileURLWithPath: arguments[3], isDirectory: true)
        let python = URL(fileURLWithPath: arguments[4])
        let pdf = support.appendingPathComponent("Missing notes.pdf")
        let defaults = UserDefaults.standard
        defaults.removeObject(forKey: WorkspaceChats.oneTurnFlag)
        defaults.set(true, forKey: WorkspaceChats.attachmentsFlag)
        defaults.set(true, forKey: "hearth.macChatPendingMessage.enabled")
        try ConnectionScopes(email: fixture.mail_scope).save(in: support)

        var checkAnswer: String? = ""
        var checksEnabled = true
        var lastCheck: [String: String]?
        var requests: [WorkspaceChats.OneTurnRequest] = []
        func make(_ handler: WorkspaceChats.OneTurnHandler? = nil) -> WorkspaceChats {
            WorkspaceChats(support: support, reply: { _ in
                .init(role: "assistant", content: fixture.local_reply)
            }, oneTurnHandler: handler, guardRoot: root, python: python, runtime: .init(
                enabled: { checksEnabled },
                run: { payload in
                    lastCheck = payload
                    guard let checkAnswer else { throw URLError(.timedOut) }
                    return checkAnswer
                }
            ))
        }
        func reply(_ request: WorkspaceChats.OneTurnRequest) -> WorkspaceChats.OneTurnReply {
            requests.append(request)
            precondition(lastCheck == ["action": "say", "phase": "classify", "chat": request.chat, "text": request.text],
                         "The check must see the same turn before the preview handler.")
            return .init(chat: request.chat, id: request.id, text: fixture.preview)
        }
        func chat(_ store: WorkspaceChats, _ id: URL) -> WorkspaceChats.Chat {
            guard let chat = store.chats.first(where: { $0.id.lastPathComponent == id.lastPathComponent }) else {
                fatalError("Missing fixture chat after opening the workspace.")
            }
            return chat
        }
        func expect(_ store: WorkspaceChats, _ id: URL, _ contents: [String]) throws {
            precondition(chat(store, id).messages.map(\.content) == contents, "Unexpected chat transcript.")
            let disk = try FirstLocalChatHistory.read(from: id)
            precondition(disk.map(\.content) == contents, "Unexpected saved transcript.")
        }
        func send(_ text: String, _ store: WorkspaceChats, _ id: URL) async {
            let current = chat(store, id).id
            store.setDraft(text, in: current)
            await store.send(in: current)
        }

        let disabled = make(reply)
        let other = disabled.create()!
        await send(fixture.other_prompt, disabled, other)
        try expect(disabled, other, [fixture.other_prompt, fixture.local_reply])
        precondition(requests.isEmpty, "The default-off flag let a turn reach the handler.")
        disabled.prepareToQuit()

        defaults.set(true, forKey: WorkspaceChats.oneTurnFlag)
        let gated = make(reply)
        let origin = gated.create()!
        checkAnswer = fixture.check_reply
        await send(fixture.prompt, gated, other)
        checkAnswer = nil
        await send(fixture.prompt, gated, other)
        checkAnswer = ""
        gated.setAttachment(pdf, in: chat(gated, other).id)
        await send(fixture.prompt, gated, other)
        let attached = chat(gated, other)
        precondition(attached.attachmentIssue?.contains("couldn’t read this PDF") == true)
        precondition(attached.draft == fixture.prompt)
        let otherHistory = [
            fixture.other_prompt, fixture.local_reply, fixture.prompt, fixture.check_reply,
            fixture.prompt, fixture.local_reply,
        ]
        try expect(gated, other, otherHistory)

        checksEnabled = false
        let noChecks = make(reply)
        let ordinary = noChecks.create()!
        await send(fixture.other_prompt, noChecks, ordinary)
        try expect(noChecks, ordinary, [fixture.other_prompt, fixture.local_reply])
        checksEnabled = true
        precondition(requests.isEmpty, "A turn without a successful empty check reached the handler.")

        let draft = "  " + fixture.prompt + "  "
        let unavailable = make()
        unavailable.load()
        await send(draft, unavailable, origin)
        let failed = chat(unavailable, origin)
        precondition(failed.sendIssue?.rawValue == fixture.retry_message && failed.canSend,
                     "The unavailable handler must offer retry and keep the draft ready.")
        precondition(failed.draft == draft && failed.pendingMessage == nil)
        try expect(unavailable, origin, [])
        unavailable.prepareToQuit()

        for wrongChat in [true, false] {
            let mismatch = make { request in
                let valid = reply(request)
                return wrongChat
                    ? .init(chat: other.lastPathComponent, id: valid.id, text: valid.text)
                    : .init(chat: valid.chat, id: UUID(), text: valid.text)
            }
            mismatch.load()
            precondition(chat(mismatch, origin).draft == draft)
            await mismatch.send(in: chat(mismatch, origin).id)
            precondition(chat(mismatch, origin).sendIssue?.rawValue == fixture.retry_message)
            precondition(chat(mismatch, origin).draft == draft)
            try expect(mismatch, origin, [])
            try expect(mismatch, other, otherHistory)
        }

        var cancel: () -> Void = {}
        let cancelled = make { request in
            let valid = reply(request)
            cancel()
            return valid
        }
        cancel = { cancelled.prepareToQuit() }
        cancelled.load()
        let accepted = await cancelled.send(in: chat(cancelled, origin).id)
        precondition(!accepted && chat(cancelled, origin).draft == draft)
        try expect(cancelled, origin, [])

        let retry = make(reply)
        retry.load()
        precondition(chat(retry, origin).draft == draft && chat(retry, origin).canSend)
        await retry.send(in: chat(retry, origin).id)
        try expect(retry, origin, [fixture.prompt, fixture.preview])
        precondition(chat(retry, origin).draft.isEmpty && chat(retry, origin).sendIssue == nil)
        retry.prepareToQuit()

        let reopened = make()
        reopened.load()
        try expect(reopened, origin, [fixture.prompt, fixture.preview])
        try expect(reopened, other, otherHistory)
        precondition(chat(reopened, origin).messages.map(\.role) == ["user", "assistant"])
        precondition(chat(reopened, origin).draft.isEmpty)
        precondition(requests.allSatisfy { $0.chat == origin.lastPathComponent && $0.text == fixture.prompt })
        precondition(Set(requests.map(\.id)).count == 4, "Each attempt needs a distinct turn ID.")
    }

    @MainActor private static func checkRecovery(_ arguments: [String]) async throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: URL(fileURLWithPath: arguments[1])))
        let support = URL(fileURLWithPath: arguments[2], isDirectory: true)
        let root = URL(fileURLWithPath: arguments[3], isDirectory: true)
        let python = URL(fileURLWithPath: arguments[4])
        let prompt = fixture.messages[0], other = fixture.messages[1]
        UserDefaults.standard.register(defaults: [
            "hearth.macChatPendingMessage.enabled": true,
            WorkspaceChats.stopReplyFlag: true,
        ])
        var whileReplying: (@MainActor () throws -> Void)?
        var localOnly = false
        var delivered: [String] = []
        let request: OllamaService.LocalRequest = { path, payload in
            switch path {
            case "show": return Data(#"{"model_info":{}}"#.utf8)
            case "status":
                precondition(payload == nil)
                return try JSONEncoder().encode(["cloud": ["disabled": localOnly]])
            case "chat":
                precondition(localOnly)
                let transcript = payload!["messages"] as! [[String: String]]
                precondition(transcript.count == 2)
                let question = transcript.last!["content"]!
                delivered.append(question)
                try await whileReplying?()
                let response = question == other ? "Other reply" : fixture.replyPrefix
                return try JSONEncoder().encode(["message": FirstLocalChatMessage(role: "assistant", content: response)])
            default: fatalError("Unexpected request")
            }
        }
        let store = WorkspaceChats(support: support, reply: { messages in
            try await OllamaService.localReply(model: "fixture", messages: messages, request: request,
                                               guardRoot: root, python: python)
        }, guardRoot: root, python: python, runtime: .init(enabled: { false }))
        let first = store.create()!, second = store.create()!
        let draft = "  " + prompt + "  "
        store.setDraft(draft, in: first)
        await store.send(in: first)
        precondition(delivered.isEmpty && store.chats[0].messages.isEmpty)
        precondition(store.chats[0].draft == draft && store.chats[0].canSend)
        precondition(store.chats[0].sendIssue == .localCheck)

        localOnly = true
        store.setDraft(other, in: second)
        await store.send(in: second)
        precondition(delivered == [other] && store.chats[1].messages.last?.content == "Other reply")
        precondition(store.chats[1].draft.isEmpty)
        precondition(store.chats[0].sendIssue == .unsent && store.chats[0].draft == draft)
        let history = try FirstLocalChatHistory.read(from: first)
        precondition(history.isEmpty)
        localOnly = false
        await store.send(in: first)
        precondition(store.chats[0].sendIssue == .localCheck && store.chats[0].draft == draft)
        precondition(delivered == [other])
        localOnly = true

        let credential = "synthetic-workspace-token-673"
        let question = "\(prompt) Bearer \(credential)"
        let pendingDraft = "  \(question)  "
        let guarded = "\(prompt) Bearer <REDACTED>"
        let otherDraft = "Draft for the second chat"
        store.setDraft(pendingDraft, in: first)
        store.setDraft(otherDraft, in: second)
        let checkPending: @MainActor () throws -> Void = {
            precondition(delivered.last == question)
            precondition(store.chats[0].draft.isEmpty, "The composer must clear while the reply is pending.")
            precondition(store.chats[0].pendingMessage == guarded)
            precondition(store.chats[0].messages.isEmpty)
            precondition(store.chats[1].pendingMessage == nil && store.chats[1].draft == otherDraft)
            precondition(store.chats[1].messages.map(\.content) == [other, "Other reply"])
            let waitingHistory = try FirstLocalChatHistory.read(from: first)
            precondition(waitingHistory.isEmpty)
        }
        whileReplying = {
            try checkPending()
            throw URLError(.networkConnectionLost)
        }
        await store.send(in: first)
        precondition(delivered == [other, question])
        let failed = store.chats[0]
        precondition(failed.sendIssue == .unfinished && failed.pendingMessage == nil && failed.messages.isEmpty)
        precondition(failed.draft == pendingDraft && failed.canSend)
        let failedHistory = try FirstLocalChatHistory.read(from: first)
        precondition(failedHistory.isEmpty)

        let newerDraft = "Follow-up typed while replying"
        whileReplying = {
            try checkPending()
            store.setDraft(newerDraft, in: first)
            throw URLError(.networkConnectionLost)
        }
        await store.send(in: first)
        precondition(delivered == [other, question, question])
        let editedFailure = store.chats[0]
        precondition(editedFailure.sendIssue == .unfinished && editedFailure.pendingMessage == nil)
        precondition(editedFailure.draft == newerDraft && editedFailure.canSend)
        let editedFailureHistory = try FirstLocalChatHistory.read(from: first)
        precondition(editedFailureHistory.isEmpty)

        store.setDraft(pendingDraft, in: first)
        whileReplying = {
            try checkPending()
            store.setDraft(newerDraft, in: first)
            guard let task = store.chats[0].pendingText else { fatalError("Expected a stoppable reply.") }
            store.stopText(in: first, task: task)
        }
        let stoppedSend = await store.send(in: first)
        precondition(!stoppedSend && delivered == [other, question, question, question])
        let stopped = store.chats[0]
        precondition(stopped.sendIssue == nil && stopped.pendingMessage == nil && stopped.messages.isEmpty)
        precondition(stopped.draft == newerDraft && stopped.canSend)
        let stoppedHistory = try FirstLocalChatHistory.read(from: first)
        precondition(stoppedHistory.isEmpty)

        store.setDraft(pendingDraft, in: first)
        whileReplying = {
            try checkPending()
            store.setDraft(newerDraft, in: first)
        }
        await store.send(in: first)
        precondition(delivered == [other, question, question, question, question])
        let completed = store.chats[0]
        precondition(completed.sendIssue == nil && completed.draft == newerDraft && completed.pendingMessage == nil)
        let saved = try FirstLocalChatHistory.read(from: first)
        precondition(saved.map(\.role) == ["user", "assistant"])
        precondition(saved.map(\.content) == [guarded, fixture.replyPrefix])
        precondition(completed.messages.map(\.role) == saved.map(\.role))
        precondition(completed.messages.map(\.content) == saved.map(\.content))
        precondition(store.chats[1].messages.map(\.content) == [other, "Other reply"])
        precondition(store.chats[1].draft == otherDraft)

        let guardFailureSupport = support.appendingPathComponent("guard-failure", isDirectory: true)
        let unavailableGuard = WorkspaceChats(support: guardFailureSupport, reply: { _ in
            fatalError("A message must not be sent when its display guard fails.")
        }, guardRoot: nil, python: python, runtime: .init(enabled: { false }))
        let blockedID = unavailableGuard.create()!
        unavailableGuard.setDraft(pendingDraft, in: blockedID)
        await unavailableGuard.send(in: blockedID)
        let blocked = unavailableGuard.chats[0]
        precondition(blocked.sendIssue == .unfinished && blocked.pendingMessage == nil && blocked.messages.isEmpty)
        precondition(blocked.draft == pendingDraft && blocked.canSend)
        let blockedHistory = try FirstLocalChatHistory.read(from: blockedID)
        precondition(blockedHistory.isEmpty)
    }

    @MainActor private static func checkTelegramLink(_ store: WorkspaceChats, fixture: Fixture) async throws {
        let suite = "hearth-telegram-check-\(UUID())"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let flow = FirstLaunchFlow(defaults: defaults)
        await flow.prepare { _ in .ready("synthetic:model") }
        flow.showConnections()
        await flow.checkConnections { _, request in
            precondition(!request)
            return .pending
        }
        flow.finish { defaults.set(true, forKey: OnboardingStore.completedKey) }
        let scopes = ConnectionScopes()
        try scopes.save(in: store.support)
        let scopeFile = ConnectionScopes.file(in: store.support)
        let initialScopes = try Data(contentsOf: scopeFile)
        let paths = HearthPaths(support: store.support)
        let env = Data("HEARTH_OLLAMA_MODEL=synthetic:model\n".utf8)
        try env.write(to: paths.envFile)
        precondition(!TelegramConnection.enabled(in: store.support))
        let link = TelegramLinkStore(support: store.support)
        precondition(link.state == nil && flow.stage == .chat)
        await seed(store, fixture: fixture)
        let nativeChats = URL(fileURLWithPath: store.support.path).appendingPathComponent("workspace-chats")
        let history = try store.chats.map { try Data(contentsOf: FirstLocalChatHistory.file(in: $0.id)) }

        let bot = paths.dataDirectory.appendingPathComponent("telegram-link-bot.json")
        try Data(#"{"botId":991111,"username":"synthetic_hearth_bot"}"#.utf8).write(to: bot)
        let now = Date(timeIntervalSince1970: 2_000_000_000)
        try link.begin(target: " @Fixture_Owner ", now: now)
        guard let pending = link.state, pending.target == "@fixture_owner" else { fatalError("Expected a pending link") }
        let receiptURL = paths.dataDirectory.appendingPathComponent("telegram-link-receipt.json")
        let receipt = TelegramLinkStore.Receipt(botId: pending.botId, requestId: pending.requestId, chatId: 711001)
        precondition(link.verifiedChat(in: pending, now: now) == nil)
        try JSONEncoder().encode(receipt).write(to: receiptURL)
        do {
            try link.approve(requestId: pending.requestId, now: now.addingTimeInterval(300))
            fatalError("An expired request must be refused")
        } catch { }
        try link.approve(requestId: pending.requestId, now: now)
        precondition(link.state?.chatId == receipt.chatId)
        let mode = try FileManager.default.attributesOfItem(atPath: paths.dataDirectory.appendingPathComponent("telegram-link.json").path)[.posixPermissions]
        precondition(mode as? Int == 0o600)
        try link.disconnect()
        precondition(link.state == nil && !FileManager.default.fileExists(atPath: receiptURL.path))

        let finalScopes = try Data(contentsOf: scopeFile)
        let finalEnv = try Data(contentsOf: paths.envFile)
        let finalHistory = try store.chats.map { try Data(contentsOf: FirstLocalChatHistory.file(in: $0.id)) }
        let directories = try FileManager.default.contentsOfDirectory(atPath: nativeChats.path)
        precondition(initialScopes == finalScopes && env == finalEnv && finalHistory == history)
        precondition(directories.count == fixture.messages.count)
        precondition(defaults.bool(forKey: OnboardingStore.completedKey) && flow.stage == .chat && flow.outcomes.isEmpty)
    }

    @MainActor private static func checkIndexClear(_ support: URL, sandboxAvailable: Bool) async throws {
        let defaults = UserDefaults(suiteName: "hearth-index-clear-check-\(UUID())")!
        defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true, HearthEngineStore.userDefaultsKey: "nb"])
        DaemonManager.preferences = defaults
        let launchctl = FakeLaunchctlRunner()
        launchctl.responses["gui/\(getuid())/com.hearth.nb"] = "pid = 42"
        DaemonManager.launchctlRunner = launchctl
        let paths = HearthPaths(support: support)
        let manager = DaemonManager(paths: paths)
        let marker = paths.dataDirectory.appendingPathComponent("connection-scopes-runtime.json")
        let database = support.appendingPathComponent("verified.db").path
        let invoked = support.appendingPathComponent("index-clear-invoked")

        for state in [[], ["41", database], ["42", database + ".other"], ["42", database]] {
            let verified = state == ["42", database]
            try JSONEncoder().encode(state).write(to: marker)
            do {
                let result = try await manager.clearLocalIndex(confirmedDatabase: database)
                precondition(verified && sandboxAvailable && result == "Local index cleared.")
            } catch DaemonManagerError.bootstrapFailed(let detail) {
                let expectedError = verified ? "sandbox_apply" : "The connection scopes runtime changed."
                precondition(!(verified && sandboxAvailable) && detail.contains(expectedError))
            }
            precondition(FileManager.default.fileExists(atPath: invoked.path) == (verified && sandboxAvailable))
        }
    }

    @MainActor private static func checkFirstLaunch(workspaceEnabled: Bool) async {
        let defaults = UserDefaults.standard
        defer { defaults.removePersistentDomain(forName: Bundle.main.bundleIdentifier!) }
        defaults.register(defaults: [FirstLaunch.flag: true, MacWorkspace.flag: workspaceEnabled])
        precondition(FirstLaunch.isActive() && MacWorkspace.enabled == workspaceEnabled)

        let state = AppState()
        let flow = FirstLaunchFlow()
        precondition(flow.stage == .welcome && state.showOnboarding && !state.canOpenWorkspace)
        state.finishFirstLaunch(flow)
        precondition(state.showOnboarding && !defaults.bool(forKey: OnboardingStore.completedKey))

        await flow.prepare { _ in .ready("synthetic:model") }
        flow.showConnections()
        state.finishFirstLaunch(flow)

        precondition(flow.stage == .chat && defaults.string(forKey: FirstLaunch.modelKey) == "synthetic:model")
        precondition(state.showOnboarding != workspaceEnabled)
        precondition(state.canOpenWorkspace == workspaceEnabled)
        precondition(defaults.bool(forKey: OnboardingStore.completedKey) == workspaceEnabled)
        precondition(FirstLaunch.isActive() != workspaceEnabled)

        // Returning user from the first-launch preview: saved model, onboarding still incomplete.
        defaults.removePersistentDomain(forName: Bundle.main.bundleIdentifier!)
        defaults.register(defaults: [FirstLaunch.flag: true, MacWorkspace.flag: workspaceEnabled])
        defaults.set("synthetic:model", forKey: FirstLaunch.modelKey)
        precondition(FirstLaunch.isActive())
        let returningState = AppState()
        let returningFlow = FirstLaunchFlow()
        precondition(returningFlow.stage == .chat)
        precondition(returningState.showOnboarding && !returningState.canOpenWorkspace)
        returningState.finishFirstLaunch(returningFlow)
        precondition(returningFlow.stage == .chat)
        precondition(returningState.showOnboarding != workspaceEnabled)
        precondition(returningState.canOpenWorkspace == workspaceEnabled)
        precondition(defaults.bool(forKey: OnboardingStore.completedKey) == workspaceEnabled)
        precondition(FirstLaunch.isActive() != workspaceEnabled)
    }

    @MainActor private static func checkTypedWeekdayReminder(_ arguments: [String]) async throws {
        let support = URL(fileURLWithPath: arguments[1], isDirectory: true)
        let python = URL(fileURLWithPath: arguments[3])
        var day = "10", hour = "8"
        var posted: [String] = []

        func helper(_ payload: [String: String]?) async throws -> String {
            let line = try await MacChecks.output(
                executable: python, arguments: ["-c", "from hearth_nb_dev.eval.mac_checks_fixture import run_typed_reminder_helper; run_typed_reminder_helper()", day, hour],
                environment: ProcessInfo.processInfo.environment, directory: support,
                input: JSONEncoder().encode(payload)
            )
            if payload == nil { return "" }
            return try JSONDecoder().decode(DaemonManager.MacCheckReply.self, from: line).reply
        }

        func make() -> WorkspaceChats {
            WorkspaceChats(support: support, reply: { _ in .init(role: "assistant", content: "Ordinary reply") },
                           guardRoot: URL(fileURLWithPath: arguments[2]), python: python,
                           runtime: .init(enabled: { true }, running: { true }, run: { try await helper($0) }, notify: { _, update in
                               posted.append(update.chat)
                               return .posted
                           }))
        }

        var workspace = make()
        try FirstLocalChatHistory.write([.init(role: "user", content: "Watering")], to: support)
        workspace.load()
        let other = workspace.create()!

        func send(_ text: String, in chat: URL, expecting phrase: String) async throws {
            workspace.setDraft(text, in: chat)
            let sent = await workspace.send(in: chat)
            let reply = try FirstLocalChatHistory.read(from: chat).last
            precondition(sent && reply?.role == "assistant" && reply?.content.contains(phrase) == true,
                         "Expected \(phrase) after \(text), got \(reply?.content ?? "no reply")")
        }

        let request = "Remind me on weekdays at 9 AM to water the basil"
        try await send("no", in: support, expecting: "Ordinary reply")
        try await send(request, in: support, expecting: "Say yes")
        try await send("Check my calendar", in: support, expecting: "Connect Calendar")
        try await send("yes", in: support, expecting: "no current proposal")
        try await send(request, in: support, expecting: "Say yes")
        try await send("yes", in: other, expecting: "Ordinary reply")
        workspace = make()
        workspace.load()
        try await send("yes", in: support, expecting: "confirmed")
        hour = "9"
        _ = try await helper(nil)
        await workspace.refreshChecks()
        workspace = make()
        workspace.load()
        await workspace.refreshChecks()

        func verifyDelivery() throws {
            let first = try FirstLocalChatHistory.read(from: support)
            let second = try FirstLocalChatHistory.read(from: other)
            precondition(first.filter { $0.update != nil }.map(\.content) == ["Reminder: water the basil"])
            precondition(second.allSatisfy { $0.update == nil } && posted == ["first"])
        }
        try verifyDelivery()
        try await send("List reminders", in: support, expecting: "water the basil")
        try await send("Stop reminder basil", in: support, expecting: "Stopped")
        day = "11"
        _ = try await helper(nil)
        await workspace.refreshChecks()
        try verifyDelivery()
        try await send("List reminders", in: support, expecting: "no confirmed reminder")
    }

    /// Refresh a scheduler-written snapshot with an isolated native profile and notification sink.
    @MainActor private static func checkWeekdayReminder(_ arguments: [String]) async throws {
        let support = URL(fileURLWithPath: arguments[1], isDirectory: true)
        let snapshot = support.appendingPathComponent("data/mac-checks.json")
        let dueID = arguments[5], dueText = arguments[6]
        let otherKey = arguments.count > 7 ? arguments[7] : nil
        var posted: [String] = []

        func run(_ payload: [String: String]) async throws -> String {
            let line = try await MacChecks.output(
                executable: URL(fileURLWithPath: arguments[3]), arguments: ["-m", "hearth_nb", "mac-check"],
                environment: ProcessInfo.processInfo.environment, directory: support,
                input: JSONEncoder().encode(payload)
            )
            return try JSONDecoder().decode(DaemonManager.MacCheckReply.self, from: line).reply
        }

        func make() -> WorkspaceChats {
            WorkspaceChats(support: support, reply: { _ in .init(role: "assistant", content: "Ordinary reply") },
                           guardRoot: URL(fileURLWithPath: arguments[2]), python: URL(fileURLWithPath: arguments[3]),
                           runtime: .init(enabled: { true }, running: { true }, run: { try await run($0) }, notify: { _, update in
                               posted.append("\(update.chat):\(update.id)")
                               return .posted
                           }))
        }

        let origin = "Watering schedule"
        let second = "Separate chat"
        try FirstLocalChatHistory.write([.init(role: "user", content: origin)], to: support)
        let other: URL
        if let otherKey {
            other = support.appendingPathComponent("workspace-chats", isDirectory: true)
                .appendingPathComponent(otherKey, isDirectory: true)
        } else {
            other = make().create()!
        }
        try FirstLocalChatHistory.write([.init(role: "user", content: second)], to: other)
        let otherFile = FirstLocalChatHistory.file(in: other)
        let otherBytes = try Data(contentsOf: otherFile)
        try Data(contentsOf: URL(fileURLWithPath: arguments[4])).write(to: snapshot, options: .atomic)

        func verify(_ workspace: WorkspaceChats) throws {
            let history = workspace.chats.first { $0.id == support }!.messages
            precondition(history.map(\.content) == [origin, dueText])
            precondition(history.last?.role == "assistant" && history.last?.update == dueID)
            precondition(workspace.chats.first { $0.id == other }?.messages.map(\.content) == [second])
            let currentOther = try Data(contentsOf: otherFile)
            precondition(currentOther == otherBytes && posted == ["first:\(dueID)"])
        }

        let workspace = make()
        await workspace.refreshChecks()
        try verify(workspace)
        await workspace.refreshChecks()
        try verify(workspace)
        let restarted = make()
        restarted.load()
        try verify(restarted)
        await restarted.refreshChecks()
        try verify(restarted)

        guard otherKey != nil else { return }

        func send(_ text: String, in chat: URL, expecting phrase: String) async {
            restarted.setDraft(text, in: chat)
            let sent = await restarted.send(in: chat)
            precondition(sent, "Could not send \(text)")
            let reply = restarted.chats.first { $0.id == chat }?.messages.last
            precondition(reply?.role == "assistant" && reply?.content.contains(phrase) == true,
                         "Expected \(phrase) after \(text), got \(reply?.content ?? "no reply")")
        }
        await send("List reminders", in: support, expecting: "water the basil")
        await send("List reminders", in: other, expecting: "stretch wrists")
        let beforeStop = restarted.chats.first { $0.id == other }!.messages.map(\.content)
        await send("Stop reminder basil", in: support, expecting: "Stopped")
        await send("List reminders", in: support, expecting: "no confirmed reminder")
        await restarted.refreshChecks()
        precondition(restarted.chats.first { $0.id == other }?.messages.map(\.content) == beforeStop)
        await send("Stop reminder stretch wrists", in: other, expecting: "Stopped")

        func transcripts(_ workspace: WorkspaceChats) -> [URL: [String]] {
            Dictionary(uniqueKeysWithValues: workspace.chats.map { ($0.id, $0.messages.map(\.content)) })
        }
        let expected = transcripts(restarted)
        let reloaded = make()
        reloaded.load()
        await reloaded.refreshChecks()
        precondition(transcripts(reloaded) == expected)
        precondition(reloaded.chats.first { $0.id == support }?.messages.filter { $0.update == dueID }.map(\.content) == [dueText])
        precondition(posted == ["first:\(dueID)"])
    }

    /// One chat turns a check on, gets its update once, and a notification opens that update.
    @MainActor private static func checkEarlyMeeting(_ arguments: [String]) async throws {
        let support = URL(fileURLWithPath: arguments[1], isDirectory: true)
        let snapshot = support.appendingPathComponent("data/mac-checks.json")
        try FileManager.default.createDirectory(at: snapshot.deletingLastPathComponent(), withIntermediateDirectories: true)
        final class Log { var calls: [[String: String]] = [], notified: [String] = [], running = true, fails = false }
        let log = Log()
        func show(_ chat: String, _ state: String?, next: String = "", updates: [String] = []) throws {
            let checks: [[String: Any]] = state.map { [["chat": chat, "state": $0, "summary": "Synthetic rule", "note": "",
                                                       "next": next, "can_resume": $0 == "paused"]] } ?? []
            let rows = updates.map { ["id": "\(chat)/\($0)", "chat": chat, "text": "Early \($0)"] }
            try JSONSerialization.data(withJSONObject: ["checks": checks, "updates": rows]).write(to: snapshot, options: .atomic)
        }
        func make() -> WorkspaceChats {
            WorkspaceChats(
                support: support, reply: { _ in .init(role: "assistant", content: "Ordinary reply") },
                guardRoot: URL(fileURLWithPath: arguments[2], isDirectory: true), python: URL(fileURLWithPath: arguments[3]),
                runtime: .init(enabled: { true }, running: { log.running }, run: { payload in
                    log.calls.append(payload)
                    if log.fails { throw URLError(.cannotConnectToHost) }
                    switch payload["action"]! {
                    case "say" where payload["text"] == FirstLaunch.suggestion:
                        try show(payload["chat"]!, "proposed")
                        return "Synthetic card"
                    case "approve":
                        try show(payload["chat"]!, "on", next: "today at 7:00 PM")
                        return "It's on. First check: today at 7:00 PM."
                    case "say": return ""
                    default: fatalError("Unexpected action")
                    }
                }, notify: { _, update in log.notified.append(update.id); return .posted }))
        }

        let store = make()
        let other = store.create()!, id = store.create()!, chat = id.lastPathComponent
        store.setDraft("Synthetic hello", in: other)
        await store.send(in: other)
        precondition(store.chats[0].messages.map(\.content) == ["Synthetic hello", "Ordinary reply"])
        store.setDraft(FirstLaunch.suggestion, in: id)
        await store.send(in: id)
        precondition(store.check(in: id)?.state == .proposed && store.check(in: other) == nil)
        precondition(store.chats[1].messages.map(\.content) == [FirstLaunch.suggestion, "Synthetic card"])
        await store.act(.approve, in: id)
        precondition(store.check(in: id)?.next == "today at 7:00 PM" && log.calls.last == ["chat": chat, "action": "approve"])
        precondition(store.chats[1].messages.suffix(2).map(\.content) == ["Turn it on", "It's on. First check: today at 7:00 PM."])

        try show(chat, "on", updates: ["2030-01-07"])
        await store.refreshChecks()
        await store.refreshChecks()
        precondition(store.chats[1].messages.last?.content == "Early 2030-01-07" && store.chats[1].messages.count == 5)
        precondition(store.chats[0].messages.count == 2 && log.notified == ["\(chat)/2030-01-07"])
        let reopened = make()
        await reopened.refreshChecks()
        precondition(reopened.chats.first { $0.id == id }!.messages.count == 5 && log.notified.count == 1)
        reopened.open(chat: chat, update: "\(chat)/2030-01-07")
        precondition(reopened.target == .init(chat: id, update: "\(chat)/2030-01-07"))
        reopened.open(chat: "missing", update: "x")
        precondition(reopened.target?.chat == id)

        log.running = false
        await store.refreshChecks()
        precondition(!store.checksRunning)
        log.fails = true
        await store.act(.pause, in: id)
        precondition(store.chats[1].error != nil && store.chats[1].messages.count == 5)
        store.setDraft("Synthetic question", in: id)
        await store.send(in: id)
        precondition(store.chats[1].messages.last?.content == "Ordinary reply")

        // HEA-649: feed a synthetic due update through the app's normal refresh and delivery path.
        struct MessageRecord: Equatable {
            let role: String
            let content: String
            let update: String?
        }
        let reminders = store.create()!, reminderChat = reminders.lastPathComponent
        func transcripts(_ workspace: WorkspaceChats) -> [URL: [MessageRecord]] {
            Dictionary(uniqueKeysWithValues: workspace.chats.map { chat in
                (chat.id, chat.messages.map { MessageRecord(role: $0.role, content: $0.content, update: $0.update) })
            })
        }
        let baseline = transcripts(store)
        precondition(baseline[other]?.count == 2 && baseline[reminders] == [])
        let due = "\(reminderChat)/routine-2030-01-08"
        let text = "Reminder: water the basil"
        var expected = baseline
        expected[reminders] = [MessageRecord(role: "assistant", content: text, update: due)]
        let expectedNotifications = log.notified + [due]
        try JSONSerialization.data(withJSONObject: ["checks": [], "updates": [["id": due, "chat": reminderChat, "text": text]]])
            .write(to: snapshot, options: .atomic)

        for _ in 0..<3 {
            await store.refreshChecks()
            precondition(transcripts(store) == expected && log.notified == expectedNotifications)
        }
        let restarted = make()
        restarted.load()
        precondition(transcripts(restarted) == expected)
        for _ in 0..<2 {
            await restarted.refreshChecks()
            precondition(transcripts(restarted) == expected && log.notified == expectedNotifications)
        }
    }

    @MainActor private static func checkMacChatContext(_ arguments: [String]) async throws {
        let guards = URL(fileURLWithPath: arguments[1], isDirectory: true)
        let python = URL(fileURLWithPath: arguments[2])
        let messages = [FirstLocalChatMessage(role: "user", content: arguments[3])]
        guard arguments.count > 4 else {
            let reply = try await OllamaService.localReply(
                model: "qwen4:35b-a3b", messages: messages, guardRoot: guards, python: python
            )
            print(reply.content)
            return
        }

        let recorded = arguments[4]
        for clockEnabled in [false, true] {
            UserDefaults.standard.set(clockEnabled, forKey: OllamaService.macLocalClockFlag)
            let reply = try await OllamaService.localReply(
                model: "synthetic:model", messages: messages, request: { path, body in
                    switch path {
                    case "show": return Data(#"{"model_info":{}}"#.utf8)
                    case "status": return Data(#"{"cloud":{"disabled":true}}"#.utf8)
                    case "chat":
                        let tools = body?["tools"]
                        precondition(tools == nil || (tools as? [Any])?.isEmpty == true,
                                     "Mac chat must declare no tools.")
                        let rows = body?["messages"] as? [[String: String]]
                        precondition(rows?.first?["role"] == "system")
                        let system = rows?.first?["content"] ?? ""
                        for guidance in ["private assistant running on the user's Mac", "before cloud services",
                                         "TextEdit", "Numbers", "Reminders", "Calendar",
                                         "Never claim to have read connected data, scheduled a reminder, or taken an action",
                                         "explain or draft in chat when you cannot take an action"] {
                            precondition(system.contains(guidance), "Missing Mac chat guidance: \(guidance)")
                        }
                        precondition(system.contains("The Mac’s local clock reads") == clockEnabled,
                                     "Clock context must match the clock preference.")
                        precondition(rows?.last == ["role": "user", "content": arguments[3]])
                        return try JSONEncoder().encode([
                            "message": FirstLocalChatMessage(role: "assistant", content: recorded)
                        ])
                    default: fatalError("Unexpected model request: \(path)")
                    }
                }, guardRoot: guards, python: python
            )
            precondition(reply.content == recorded, "The recorded reply did not reach chat.")
            print(reply.content)
        }
    }

    /// HEA-505: first launch, skip every connection, ask in chat, choose a calendar, approve, and get the update in that chat.
    /// The checks come from the real service (`mac_experience_driver.py`); only the model, calendar and clock are synthetic.
    @MainActor private static func checkContactDetails(_ arguments: [String]) async throws {
        let support = URL(fileURLWithPath: arguments[1], isDirectory: true)
        let guards = URL(fileURLWithPath: arguments[2], isDirectory: true)
        let python = URL(fileURLWithPath: arguments[3])
        let flag = arguments[4], prompt = arguments[5], reply = arguments[6]
        let masked = Array(arguments[7...])
        let defaults = UserDefaults.standard
        defer { defaults.removeObject(forKey: flag) }
        defaults.removeObject(forKey: flag)
        precondition(defaults.object(forKey: flag) == nil, "The default check requires an unset preference.")

        let request: OllamaService.LocalRequest = { path, _ in
            switch path {
            case "show": return Data(#"{"model_info":{}}"#.utf8)
            case "status": return Data(#"{"cloud":{"disabled":true}}"#.utf8)
            case "chat":
                return try JSONEncoder().encode(["message": FirstLocalChatMessage(role: "assistant", content: reply)])
            default: fatalError("Unexpected model request: \(path)")
            }
        }
        let store = WorkspaceChats(
            support: support,
            reply: { try await OllamaService.localReply(
                model: "synthetic:model", messages: $0, request: request, guardRoot: guards, python: python
            ) },
            guardRoot: guards, python: python, runtime: .init(enabled: { false })
        )

        func checkTurn(expected: [String], mode: String) async throws {
            let id = store.create()!
            store.setDraft(prompt, in: id)
            let sent = await store.send(in: id)
            let chat = store.chats.first { $0.id == id }!
            precondition(sent && chat.error == nil, "Workspace send failed for \(mode).")
            precondition(chat.messages.map(\.role) == ["user", "assistant"])
            precondition(chat.messages.map(\.content) == expected, "Incorrect bubble content for \(mode).")
            let reopened = try FirstLocalChatHistory.read(from: id)
            precondition(reopened.map(\.role) == ["user", "assistant"] && reopened.map(\.content) == expected,
                         "Saved transcript differs from the expected bubbles for \(mode).")
        }

        try await checkTurn(expected: [prompt, reply], mode: "unset preference")
        defaults.set(false, forKey: flag)
        try await checkTurn(expected: masked, mode: "explicit false")
    }

    @MainActor private static func checkExperience(_ arguments: [String]) async throws {
        struct Reply: Decodable { let reply: String }
        let support = URL(fileURLWithPath: arguments[1], isDirectory: true), python = URL(fileURLWithPath: arguments[3])
        let defaults = UserDefaults.standard
        defer { defaults.removePersistentDomain(forName: Bundle.main.bundleIdentifier!) }
        defaults.register(defaults: [FirstLaunch.flag: true, MacWorkspace.flag: true])
        let state = AppState(), flow = FirstLaunchFlow()
        await flow.prepare { _ in .ready("synthetic:model") }
        flow.showConnections()
        await flow.checkConnections { _, request in
            precondition(!request, "Skipping must not ask macOS for access")
            return .pending
        }
        state.finishFirstLaunch(flow)
        precondition(state.canOpenWorkspace && FirstLaunchConnection.allCases.allSatisfy { flow.outcome($0) == .pending })
        precondition(!TelegramConnection.enabled(in: support))

        let data = support.appendingPathComponent("data")
        try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
        try ConnectionScopes().save(in: support)
        let environment = ProcessInfo.processInfo.environment.merging([
            "HEARTH_DATA_DIR": data.path, "HEARTH_NB_MAC_CHECKS_ENABLED": "1", "HEARTH_NB_CONNECTION_SCOPES": "1",
        ]) { $1 }
        var at = "2030-01-07T10:00", notified: [String] = []
        func service(_ payload: [String: String]) async throws -> String {
            let line = try await MacChecks.output(
                executable: python, arguments: ["-m", "hearth_nb_dev.eval.mac_experience_driver"], environment: environment,
                directory: support, input: JSONEncoder().encode(payload.merging(["at": at]) { $1 }))
            return try JSONDecoder().decode(Reply.self, from: line).reply
        }
        let store = WorkspaceChats(
            support: support, reply: { _ in .init(role: "assistant", content: "Ordinary reply") },
            guardRoot: URL(fileURLWithPath: arguments[2], isDirectory: true), python: python,
            runtime: .init(enabled: { true }, running: { true }, run: service, notify: { _, update in notified.append(update.chat); return .posted }))
        let other = store.create()!, id = store.create()!
        func say(_ text: String, in chat: URL) async -> String {
            store.setDraft(text, in: chat)
            await store.send(in: chat)
            return store.chats.first { $0.id == chat }!.messages.last!.content
        }
        let ordinary = await say("Synthetic hello", in: other)
        precondition(ordinary == "Ordinary reply")
        let skipped = await say(FirstLaunch.suggestion, in: id)
        precondition(skipped.contains("Choose a calendar") && store.check(in: id) == nil, skipped)

        var scopes = ConnectionScopes.load(in: support)
        scopes.calendar = .init(id: "synthetic", label: "Work · Test")
        try scopes.save(in: support)
        let card = await say(FirstLaunch.suggestion, in: id)
        precondition(card.contains("Work · Test") && store.check(in: id)?.state == .proposed, card)
        // Nothing runs before the person turns it on.
        at = "2030-01-07T19:01"
        _ = try await service(["action": "tick"])
        await store.refreshChecks()
        precondition(store.chats.first { $0.id == id }!.messages.last?.content == card && notified.isEmpty)
        at = "2030-01-07T18:00"
        await store.act(.approve, in: id)
        precondition(store.check(in: id)?.state == .on && store.check(in: id)?.next == "today at 7:00 PM")

        at = "2030-01-07T19:01"
        for _ in 0..<2 {
            _ = try await service(["action": "tick"])
            await store.refreshChecks()
        }
        let heard = store.chats.first { $0.id == id }!.messages.map(\.content).filter { $0.hasPrefix("Heads up") }
        precondition(heard == ["Heads up: your first meeting tomorrow, “Synthetic standup”, starts at 8:30 AM."], "\(heard)")
        precondition(notified == [id.lastPathComponent] && store.check(in: other) == nil)
        precondition(store.chats.first { $0.id == other }!.messages.count == 2)
    }

    /// Delivery outcomes stay separate, the panel shows only listed fields, and reading it changes nothing.
    @MainActor private static func checkDebug(_ arguments: [String]) async throws {
        let support = URL(fileURLWithPath: arguments[1], isDirectory: true), run = "0123456789ab"
        let markers = ["MARKBODY", "MARKDOCUMENT", "MARKCREDENTIAL", "MARKTOKEN"]
        try FileManager.default.createDirectory(at: support.appendingPathComponent("data"), withIntermediateDirectories: true)
        var notified = MacDelivery.Outcome.failed
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("No reply expected") }, guardRoot: nil,
                                   runtime: .init(enabled: { true }, running: { true }, run: { _ in "" }, notify: { _, _ in notified }))
        let id = store.create()!, chat = id.lastPathComponent
        func publish(_ update: String, run: String) throws {
            try JSONSerialization.data(withJSONObject: ["checks": [], "updates": [["id": update, "chat": chat, "text": "MARKBODY", "run": run]]])
                .write(to: support.appendingPathComponent("data/mac-checks.json"), options: .atomic)
        }
        func outcomes(_ run: String) -> [String] {
            MacDelivery.load(in: support).filter { $0.run == run }.map { "\($0.step) \($0.outcome) \($0.attempts) \($0.reason?.rawValue ?? "-")" }
        }
        try publish("one", run: run)
        await store.refreshChecks()
        await store.refreshChecks()
        precondition(outcomes(run) == ["chat saved 1 -", "notification failed 1 macos_refused"], "\(outcomes(run))")
        // A chat that can't be written fails, counts its retries, then succeeds.
        notified = .posted
        let file = FirstLocalChatHistory.file(in: id)
        try FileManager.default.setAttributes([.posixPermissions: 0o500], ofItemAtPath: file.deletingLastPathComponent().path)
        try publish("two", run: "ba9876543210")
        await store.refreshChecks()
        await store.refreshChecks()
        precondition(outcomes("ba9876543210") == ["chat failed 2 write_failed"], "\(outcomes("ba9876543210"))")
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: file.deletingLastPathComponent().path)
        await store.refreshChecks()
        precondition(outcomes("ba9876543210") == ["chat saved 3 -", "notification posted 1 -"])

        func state() throws -> [String: Data] {
            let files = FileManager.default.enumerator(at: support, includingPropertiesForKeys: nil)!.allObjects as! [URL]
            return try Dictionary(uniqueKeysWithValues: files.filter { !$0.hasDirectoryPath }.map { ($0.path, try Data(contentsOf: $0)) })
        }
        let before = try state()
        // Unlisted fields carry the markers; they have no place in the panel.
        let extra = Dictionary(uniqueKeysWithValues: markers.map { ($0, $0 as Any) })
        let event: [String: Any] = ["at": "2030-01-07 19:01:00", "run": run, "attempts": 1, "text": "MARKBODY"]
        let steps = [("source", "read"), ("decision", "early"), ("chat", "saved"), ("notification", "failed")]
        let report: [String: Any] = [
            "runtime": extra.merging(["Restarts": 2, "Last heartbeat": NSNull(), "Service version": "0.0.1"]) { $1 }, "model": extra, "access": extra,
            "delivery": extra.merging(["Chat write": "saved", "Notification": "failed", "Notification failure": "macos_refused"]) { $1 },
            "checks": [extra.merging(["Run ID": run, "State": "Enabled"]) { $1 }],
            "events": steps.map { event.merging(["step": $0.0, "outcome": $0.1]) { $1 } } + [event.merging(["run": "other", "step": "source", "outcome": "read"]) { $1 }],
        ]
        let data = try JSONSerialization.data(withJSONObject: report)
        var requested = false
        let content = await MacDebugContent.load(support: support, status: { _, request in requested = requested || request; return .denied }, report: { data })
        precondition(!requested && content.report != nil)
        let text = content.text
        precondition(markers.allSatisfy { !text.contains($0) })
        for section in MacDebugContent.Section.allCases { precondition(text.contains(section.rawValue + "\n")) }
        for line in ["Restarts: 2", "Last heartbeat: Unknown", "Model: Unknown", "Calendar permission: Access denied", "Chat write: saved",
                     "Notification: failed", "Notification failure: macos_refused", "Telegram: Off", "State: Enabled"] {
            precondition(text.contains(line), line)
        }
        precondition(content.runs == ["other", run] && content.log(run: run).map { $0.split(separator: " ").suffix(2).joined(separator: " ") }
            == steps.map { "\($0.0) \($0.1)" })
        let missing = await MacDebugContent.load(support: support, status: { _, _ in .pending }, report: { throw URLError(.timedOut) })
        precondition(missing.lines(.runtime).contains("Process: Unavailable") && missing.log() == ["Unavailable"])
        precondition(missing.lines(.checks).allSatisfy { $0.hasSuffix(": Unavailable") })
        let after = try state()
        precondition(after == before, "Reading Debug changed stored data")
    }

    @MainActor private static func seed(_ store: WorkspaceChats, fixture: Fixture) async {
        store.load()
        precondition(store.chats.count == (fixture.history.isEmpty ? 0 : 1))
        let ids = fixture.messages.map { message in
            let id = store.create()!
            store.setDraft(message, in: id)
            return id
        }
        // Each pending reply must land in its original chat.
        await withTaskGroup(of: Void.self) { group in
            for id in ids { group.addTask { await store.send(in: id) } }
        }
        reopen(store, fixture: fixture)
    }

    @MainActor private static func checkLaunchLock(_ store: WorkspaceChats, fixture: Fixture, arguments: [String]) async {
        let defaults = UserDefaults.standard
        defaults.register(defaults: [AppLock.preference: true])
        let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                             styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        window.ignoresMouseEvents = true
        let flagOffStore = makeStore(fixture, arguments: arguments)
        window.contentView = NSHostingView(rootView: MacWorkspace(store: flagOffStore, authenticate: {
            fatalError("Workspace requested authentication with the feature flag off")
        }))
        window.orderBack(nil)
        defer { window.orderOut(nil); window.contentView = nil }

        let replyLabel = "Hearth, " + fixture.replyPrefix + fixture.messages.last!
        let workspaceLabels: Set<String> = ["Chat sidebar", "Find in Chats", "New Chat", "Connections", replyLabel]
        func waitFor(_ expected: Set<String>) async -> Set<String> {
            let deadline = ContinuousClock.now + .seconds(3)
            var labels: Set<String>
            repeat {
                labels = await Task.detached { workspaceAccessibility().labels }.value
                if expected.isSubset(of: labels) { return labels }
                await Task.yield()
            } while ContinuousClock.now < deadline
            fatalError("Missing \(expected.subtracting(labels).sorted()) in workspace accessibility tree: \(labels.sorted())")
        }

        let flagOffLabels = await waitFor(workspaceLabels)
        precondition(!flagOffLabels.contains("Unlock"), "Workspace showed Unlock with the feature flag off")

        defaults.register(defaults: [AppLock.flag: true])
        var outcomes: [AppLock.Outcome] = [.failed, .cancelled, .unavailable, .unlocked]
        window.contentView = NSHostingView(rootView: MacWorkspace(store: store, authenticate: {
            precondition(!outcomes.isEmpty, "Unexpected authentication attempt")
            return outcomes.removeFirst()
        }))
        func assertLocked(_ expected: Set<String>) async {
            let labels = await waitFor(expected.union(["Unlock"]))
            precondition(labels.isDisjoint(with: workspaceLabels),
                         "Locked workspace exposed content: \(labels.sorted())")
            precondition(store.chats.isEmpty, "Workspace loaded saved chats before authentication")
        }
        func pressUnlock() {
            // An in-process AX press invokes the SwiftUI button on the caller's thread.
            precondition(workspaceAccessibility(press: "Unlock").pressed, "Unlock action was unavailable")
        }
        await assertLocked(["Hearth is locked"])
        for notice in ["Couldn’t unlock Hearth. Try again.", "Unlock cancelled. Try again when you’re ready.",
                       "Mac authentication is unavailable. Try again."] {
            pressUnlock()
            await assertLocked([notice])
        }
        pressUnlock()
        let labels = await waitFor(workspaceLabels)
        precondition(!labels.contains("Unlock"), "Unlock screen remained after authentication")
        reopen(store, fixture: fixture)
    }

    @MainActor private static func checkAppLockSetting(_ store: WorkspaceChats, fixture: Fixture, phase: String) async {
        func panel() -> NSPanel {
            let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                                styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            return panel
        }
        let settings = panel(), workspace = panel()
        defer {
            for window in [settings, workspace] {
                window.orderOut(nil)
                window.contentView = nil
            }
        }
        let toggle = "Lock Hearth with Touch ID"
        let refusals: [(AppLock.Outcome, String)] = [
            (.failed, "Couldn’t change the app lock. Try again."),
            (.cancelled, "App lock change cancelled."),
            (.unavailable, "Mac authentication is unavailable. Try again."),
        ]
        let changesPreference = phase == "enable" || phase == "disable"
        var outcomes = changesPreference ? refusals.map(\.0) + [.unlocked] : []
        settings.contentView = NSHostingView(rootView: SettingsContent(
            available: true, onboarding: false, openConnections: {}, perform: { _ in },
            authenticate: {
                precondition(!outcomes.isEmpty, "Unexpected Settings authentication")
                return outcomes.removeFirst()
            }
        ))
        settings.orderBack(nil)

        func waitFor(_ expected: Set<String>, toggleValue: Bool? = nil) async -> Set<String> {
            let deadline = ContinuousClock.now + .seconds(3)
            var state: (labels: Set<String>, pressed: Bool, toggleValue: Bool?)
            repeat {
                state = await Task.detached { workspaceAccessibility(toggle: toggle) }.value
                if expected.isSubset(of: state.labels), toggleValue == nil || state.toggleValue == toggleValue {
                    return state.labels
                }
                await Task.yield()
            } while ContinuousClock.now < deadline
            fatalError("Missing \(expected.subtracting(state.labels).sorted()) or wrong toggle value \(String(describing: state.toggleValue)); labels \(state.labels.sorted())")
        }
        if phase == "flag-off" {
            let labels = await waitFor(["Hearth settings"])
            precondition(!labels.contains(toggle))
            return
        }

        let startsEnabled = phase == "disable"
        let defaults = UserDefaults.standard
        _ = await waitFor([toggle], toggleValue: startsEnabled)
        precondition(defaults.bool(forKey: AppLock.preference) == startsEnabled)
        let screenCenter = NotificationCenter()
        let workspaceLabels: Set<String> = ["Chat sidebar", "Find in Chats", "Hearth, " + fixture.history.last!.content]
        workspace.contentView = NSHostingView(rootView: MacWorkspace(store: store, authenticate: {
            .unlocked
        }, screenLockCenter: screenCenter))
        workspace.orderBack(nil)

        func verifyUnlocked() async {
            let labels = await waitFor(workspaceLabels)
            precondition(!labels.contains("Unlock"), "Workspace showed Unlock while unlocked")
        }
        func verifyLockedThenUnlock() async {
            let labels = await waitFor(["Hearth is locked", "Unlock"])
            precondition(labels.isDisjoint(with: workspaceLabels), "Locked workspace exposed chat content")
            precondition(workspaceAccessibility(press: "Unlock").pressed, "Unlock action was unavailable")
            await verifyUnlocked()
        }

        if startsEnabled { await verifyLockedThenUnlock() } else { await verifyUnlocked() }

        if changesPreference {
            for (_, notice) in refusals {
                precondition(workspaceAccessibility(press: toggle, toggle: toggle).pressed, "Setting was unavailable")
                _ = await waitFor([notice], toggleValue: startsEnabled)
                precondition(defaults.bool(forKey: AppLock.preference) == startsEnabled, "Refused change was saved")
            }
            precondition(workspaceAccessibility(press: toggle, toggle: toggle).pressed, "Setting was unavailable")
            _ = await waitFor([toggle], toggleValue: !startsEnabled)
            precondition(outcomes.isEmpty, "Changing Settings skipped authentication")
            precondition(defaults.bool(forKey: AppLock.preference) != startsEnabled, "Successful change was not saved")
        }

        for (center, event) in [
            (NSWorkspace.shared.notificationCenter, NSWorkspace.willSleepNotification),
            (screenCenter, Notification.Name("com.apple.screenIsLocked")),
        ] {
            center.post(name: event, object: nil)
            if phase == "enable" { await verifyLockedThenUnlock() } else { await verifyUnlocked() }
        }
    }

    // Read this process's accessibility tree off the main thread so AppKit can serve AX requests.
    nonisolated private static func workspaceAccessibility(
        press: String? = nil, toggle: String? = nil
    ) -> (labels: Set<String>, pressed: Bool, toggleValue: Bool?) {
        var labels: Set<String> = []
        var pressed = false
        var toggleValue: Bool?
        func visit(_ element: AXUIElement) {
            guard !pressed else { return }
            func read(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            let text = ["AXTitle", "AXDescription", "AXValue"].compactMap { read($0) as? String }
            labels.formUnion(text)
            let role = read("AXRole") as? String
            if let toggle, text.contains(toggle), role == "AXCheckBox",
               (read("AXEnabled") as? NSNumber)?.boolValue == true {
                toggleValue = (read("AXValue") as? NSNumber)?.boolValue
            }
            if let press, text.contains(press), role == "AXButton" || role == "AXCheckBox" {
                pressed = AXUIElementPerformAction(element, kAXPressAction as CFString) == .success
                if pressed { return }
            }
            for child in read("AXChildren") as? [AXUIElement] ?? [] { visit(child) }
        }
        let application = AXUIElementCreateApplication(getpid())
        if toggle != nil {
            // Bound AX calls as well as the polling loop when AppKit is busy rebuilding a window.
            AXUIElementSetMessagingTimeout(application, 0.25)
        }
        visit(application)
        return (labels, pressed, toggleValue)
    }

    @MainActor private static func reopen(_ store: WorkspaceChats, fixture: Fixture) {
        store.load()
        let hasLegacy = !fixture.history.isEmpty
        precondition(store.chats.count == fixture.messages.count + (hasLegacy ? 1 : 0))
        precondition(Set(store.chats.map(\.id)).count == store.chats.count)
        if hasLegacy {
            let legacy = store.chats[0]
            precondition(legacy.messages.map(\.content) == fixture.history.map(\.content))
            precondition(legacy.messages.map(\.role) == fixture.history.map(\.role))
        }
        for message in fixture.messages {
            let chat = store.chats.first { $0.title == message }!
            precondition(chat.messages.map(\.content) == [message, fixture.replyPrefix + message])
            precondition(chat.messages.map(\.role) == ["user", "assistant"])
            precondition(chat.draft.isEmpty && chat.error == nil)
        }
    }

    @MainActor private static func checkDeleteConfirmation(_ arguments: [String]) async throws {
        struct Scenario: Decodable {
            let flag: String
            let reply: String
            let invalidConfirmations: [String]
            let removed: [String]
            let preserved: [String]
        }
        NSApplication.shared.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        let scenario = try JSONDecoder().decode(Scenario.self, from: Data(contentsOf: URL(fileURLWithPath: arguments[1])))
        let support = URL(fileURLWithPath: arguments[2], isDirectory: true)
        let home = URL(fileURLWithPath: arguments[3], isDirectory: true)
        let paths = HearthPaths(support: support, appBundleURL: home.appendingPathComponent("Applications/Hearth.app"))
        let suite = "hearth.delete-fixture.\(UUID())"
        let defaults = UserDefaults(suiteName: suite)!
        let settings = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 640, height: 480),
                               styleMask: [.titled, .closable], backing: .buffered, defer: false)
        settings.isReleasedWhenClosed = false
        defer {
            settings.close()
            defaults.removePersistentDomain(forName: suite)
        }

        let entry = "Delete all Hearth data…"
        let title = "Delete all Hearth data?"
        let confirmation = "Delete all Hearth data"
        var resetCount = 0
        var resetError: Error?
        var authentication: CheckedContinuation<AppLock.Outcome, Never>?
        let reset: @MainActor () -> Void = {
            resetCount += 1
            do {
                try HearthUninstallService.resetData(paths: paths, home: home)
            } catch {
                resetError = error
            }
        }
        func show(reset: (@MainActor () -> Void)?) {
            settings.contentView = NSHostingView(rootView: SettingsContent(
                available: true, onboarding: false, openConnections: {}, perform: { _ in },
                reset: reset, authenticateReset: {
                    await withCheckedContinuation { authentication = $0 }
                }
            ).defaultAppStorage(defaults))
            settings.makeKeyAndOrderFront(nil)
        }
        func wait(_ reason: String, until condition: () -> Bool) async {
            let deadline = ContinuousClock.now + .seconds(3)
            repeat {
                if condition() { return }
                await Task.yield()
            } while ContinuousClock.now < deadline
            fatalError(reason)
        }
        func expectIntact() throws {
            precondition(resetCount == 0 && authentication == nil)
            for relative in scenario.removed + scenario.preserved {
                let contents = try String(contentsOf: home.appendingPathComponent(relative), encoding: .utf8)
                precondition(contents == scenario.reply, "Confirmation changed \(relative)")
            }
        }
        func nodes() -> [NSObject] {
            guard let view = settings.contentView else { return [] }
            view.layoutSubtreeIfNeeded()
            return descendants(view)
        }
        func names(_ node: NSObject) -> [String] {
            ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
                attribute(node, $0) as? String
            }
        }
        func labels() -> Set<String> { Set(nodes().flatMap(names)) }
        func button(_ name: String) -> NSObject? {
            nodes().first { attribute($0, "accessibilityRole") as? String == "AXButton" && names($0).contains(name) }
        }
        func press(_ name: String) {
            let action = NSSelectorFromString("accessibilityPerformPress")
            guard let node = button(name), node.responds(to: action) else {
                preconditionFailure("Missing action: \(name); visible content: \(labels())")
            }
            _ = node.perform(action)
        }
        func confirmationEnabled() -> Bool? {
            let selector = NSSelectorFromString("isAccessibilityEnabled")
            guard let node = button(confirmation), node.responds(to: selector) else { return nil }
            // SwiftUI's node exposes this selector without conforming to NSAccessibilityProtocol.
            let isEnabled = unsafeBitCast(node.method(for: selector), to: (@convention(c) (AnyObject, Selector) -> Bool).self)
            return isEnabled(node, selector)
        }
        func typeConfirmation(_ text: String) {
            func fields(in view: NSView) -> [NSTextField] {
                (view as? NSTextField).map { [$0] } ?? view.subviews.flatMap(fields)
            }
            guard let view = settings.contentView,
                  let field = fields(in: view).first(where: { $0.isEditable }) else {
                preconditionFailure("Missing confirmation field")
            }
            field.selectText(nil)
            guard let editor = field.currentEditor() as? NSTextView else {
                preconditionFailure("Confirmation field did not open its text editor")
            }
            editor.selectAll(nil)
            editor.insertText(text, replacementRange: editor.selectedRange())
            precondition(editor.string == text, "Confirmation field did not receive the typed text")
        }

        show(reset: reset)
        await wait("Settings did not appear") { labels().contains("Hearth settings") }
        let initial = labels()
        precondition(!initial.contains(entry), "Reset was visible by default")

        defaults.set(true, forKey: scenario.flag)
        show(reset: nil)
        await wait("Settings did not appear without a handler") { labels().contains("Hearth settings") }
        let withoutHandler = labels()
        precondition(!withoutHandler.contains(entry), "Reset appeared without a handler")

        show(reset: reset)
        await wait("Reset was missing with flag and handler") { labels().contains(entry) }
        func open() async {
            press(entry)
            await wait("Confirmation did not open") { labels().contains(title) }
        }
        func authenticate() async {
            typeConfirmation("DELETE")
            await wait("Exact DELETE did not enable confirmation") { confirmationEnabled() == true }
            press(confirmation)
            await wait("Confirmation did not request Mac authentication") { authentication != nil }
        }
        func finishAuthentication(_ outcome: AppLock.Outcome) {
            let pending = authentication!
            authentication = nil
            pending.resume(returning: outcome)
        }

        await open()
        let warning = labels()
        precondition(warning.contains { $0.contains("local chats, memory, checks, logs, settings and stored credentials") })
        precondition(warning.contains("Connected services themselves are unaffected."))
        for invalid in [""] + scenario.invalidConfirmations {
            typeConfirmation(invalid)
            let enabled = confirmationEnabled()
            precondition(enabled == false, "Invalid confirmation enabled deletion: \(invalid.debugDescription)")
        }
        press("Cancel")
        await wait("Cancel did not close confirmation") { !labels().contains(title) }
        try expectIntact()

        await open()
        await authenticate()
        press("Cancel")
        await wait("Cancel did not close confirmation during authentication") { !labels().contains(title) }
        finishAuthentication(.unlocked)
        await open()
        try expectIntact()

        await authenticate()
        settings.close()
        settings.contentView = nil
        await wait("Dismissal did not close confirmation") { !labels().contains(title) }
        finishAuthentication(.unlocked)
        show(reset: reset)
        await open()
        let reopenedEnabled = confirmationEnabled()
        precondition(reopenedEnabled == false, "Reopening kept the previous confirmation")
        try expectIntact()

        for (outcome, notice): (AppLock.Outcome, String) in [
            (.failed, "Mac authentication failed. Try again."),
            (.cancelled, "Mac authentication was cancelled."),
            (.unavailable, "Mac authentication is unavailable. Try again."),
        ] {
            await authenticate()
            finishAuthentication(outcome)
            await wait("Missing authentication refusal") { labels().contains(notice) }
            try expectIntact()
        }
        await authenticate()
        finishAuthentication(.unlocked)
        await wait("Successful confirmation did not return to Settings and reset once") {
            let visible = labels()
            return resetCount == 1 && visible.contains(entry) && !visible.contains(title)
        }
        if let resetError { throw resetError }
        let files = FileManager.default
        for relative in scenario.removed {
            precondition(!files.fileExists(atPath: home.appendingPathComponent(relative).path),
                         "Confirmed reset left \(relative) behind")
        }
        for relative in scenario.preserved {
            let contents = try Data(contentsOf: home.appendingPathComponent(relative))
            precondition(contents == Data(scenario.reply.utf8), "Confirmed reset changed \(relative)")
        }
        try HearthUninstallService.resetData(paths: paths, home: home)

        let blocked = home.appendingPathComponent("blocked-reset", isDirectory: true)
        try files.createDirectory(at: blocked, withIntermediateDirectories: false)
        let blockedPaths = HearthPaths(support: blocked, appBundleURL: paths.appBundleURL)
        let chat = FirstLocalChatHistory.file(in: blocked)
        try scenario.reply.write(to: chat, atomically: true, encoding: .utf8)
        try files.setAttributes([.posixPermissions: 0o500], ofItemAtPath: blocked.path)
        defer { try? files.setAttributes([.posixPermissions: 0o700], ofItemAtPath: blocked.path) }
        do {
            try HearthUninstallService.resetData(paths: blockedPaths, home: home)
            preconditionFailure("Reset hid a deletion permission error")
        } catch CocoaError.fileWriteNoPermission {
            let contents = try String(contentsOf: chat, encoding: .utf8)
            precondition(contents == scenario.reply, "Failed deletion changed the chat")
        }
    }

    @MainActor private static func checkSettingsAppearance(_ store: WorkspaceChats) async {
        let app = NSApplication.shared
        app.appearance = NSAppearance(named: .darkAqua)
        precondition(app.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua)
        app.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        let suite = "hearth.settings-fixture.\(UUID())"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let navigation = SettingsNavigation()
        func panel<Content: View>(_ content: Content) -> NSPanel {
            let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                                 styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            window.ignoresMouseEvents = true
            window.contentView = NSHostingView(rootView: content.defaultAppStorage(defaults))
            return window
        }
        let workspace = panel(MacWorkspace(store: store, navigation: navigation) { _, request in
            precondition(!request)
            return .pending
        })
        let settings = panel(SettingsContent(available: true, onboarding: false, openConnections: {
            navigation.openConnections(available: true) { workspace.orderFront(nil) }
        }, perform: { _ in preconditionFailure("The fixture stops before running any Settings command") }))
        settings.orderFront(nil)
        defer {
            settings.close()
            workspace.close()
        }

        func nodes(in window: NSWindow) -> [NSObject] {
            let view = window.contentView!
            view.layoutSubtreeIfNeeded()
            return descendants(view)
        }
        func label(_ node: NSObject) -> String? {
            attribute(node, "accessibilityLabel") as? String
        }
        func waitFor(_ window: NSWindow, _ expected: String) async {
            let deadline = ContinuousClock.now + .seconds(3)
            var labels: [String]
            repeat {
                labels = nodes(in: window).flatMap { node in
                    ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
                        attribute(node, $0) as? String
                    }
                }
                if labels.contains(expected) { return }
                await Task.yield()
            } while ContinuousClock.now < deadline
            fatalError("Missing \(expected) in \(labels)")
        }
        func press(_ title: String) {
            let action = NSSelectorFromString("accessibilityPerformPress")
            guard let button = nodes(in: settings).first(where: {
                attribute($0, "accessibilityRole") as? String == "AXButton" && label($0) == title
            }), button.responds(to: action) else { preconditionFailure("Missing Settings button label: \(title)") }
            _ = button.perform(action)
        }
        func verifyPalette(_ window: NSWindow, name: String, colors: [UInt32]) {
            precondition(window.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .aqua,
                         "\(name) must use the light appearance")
            let view = window.contentView!
            let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
            view.cacheDisplay(in: view.bounds, to: bitmap)
            var missing = Set(colors)
            for y in stride(from: 0, to: bitmap.pixelsHigh, by: 4) {
                for x in stride(from: 0, to: bitmap.pixelsWide, by: 4) {
                    guard let pixel = bitmap.colorAt(x: x, y: y)?.usingColorSpace(.sRGB) else { continue }
                    let channels = [pixel.redComponent, pixel.greenComponent, pixel.blueComponent]
                    missing = missing.filter { rgb in
                        let expected = [rgb >> 16, (rgb >> 8) & 255, rgb & 255]
                        // Allow for display color-space conversion when AppKit caches the view.
                        return zip(channels, expected).contains { abs($0.0 * 255 - CGFloat($0.1)) > 6 }
                    }
                    if missing.isEmpty { return }
                }
            }
            preconditionFailure("\(name) did not render palette colors \(missing.map { String($0, radix: 16) })")
        }

        await waitFor(settings, "Hearth settings")
        verifyPalette(settings, name: "Settings", colors: [0xF1F1F0])
        press("Open Connections")
        await waitFor(workspace, "Review Privacy & Security")
        precondition(workspace.isVisible && navigation.request == nil, "Connections did not open in the workspace")
        verifyPalette(workspace, name: "Workspace", colors: [0xF1F1F0, 0xDADBE2])
        press("Advanced…")
        await waitFor(settings, "Show .env in Finder")
        press("Back to Settings")
        await waitFor(settings, "Hearth settings")
        press("Uninstall options…")
        await waitFor(settings, "Uninstall, keep my data…")
        await waitFor(settings, "Remove everything…")
    }

    @MainActor private static func checkPalette() {
        for (color, rgb) in [
            (WorkspacePalette.salt, 0xF1F1F0), (WorkspacePalette.slate, 0xDADBE2),
            (WorkspacePalette.ink, 0x222438), (WorkspacePalette.cobalt, 0x384BDF)
        ] {
            let swatch = NSColor(color).usingColorSpace(.sRGB)!
            let bytes = [swatch.redComponent, swatch.greenComponent, swatch.blueComponent].map {
                Int(($0 * 255).rounded())
            }
            precondition(bytes == [rgb >> 16, (rgb >> 8) & 255, rgb & 255])
        }
    }
}

@MainActor private func makeStore(_ fixture: Fixture, arguments: [String]) -> WorkspaceChats {
    WorkspaceChats(
        support: URL(fileURLWithPath: arguments[2], isDirectory: true),
        reply: { transcript in
            let content = transcript.last!.content
            precondition(fixture.messages.contains(content) && transcript.count == 1)
            return .init(role: "assistant", content: fixture.replyPrefix + content)
        },
        guardRoot: URL(fileURLWithPath: arguments[3], isDirectory: true),
        python: URL(fileURLWithPath: arguments[4]),
        runtime: .init(enabled: { false })
    )
}

// The bundle entry point uses the actual workspace view with isolated app support and reply.
struct WorkspaceTestHost: App {
    @State private var store: WorkspaceChats
    @State private var ready: Bool

    init() {
        let arguments = Array(CommandLine.arguments.dropFirst())
        _ready = State(initialValue: !arguments.dropFirst(5).contains("synthetic-first-launch"))
        let data = try! Data(contentsOf: URL(fileURLWithPath: arguments[1]))
        let fixture = try! JSONDecoder().decode(Fixture.self, from: data)
        _store = State(initialValue: makeStore(fixture, arguments: arguments))
    }

    var body: some Scene {
        Window("Workspace Fixture", id: "fixture") {
            if ready {
                MacWorkspace(store: store) { _, request in
                    precondition(!request)
                    return .pending
                }
            } else {
                ProgressView().task {
                    let suite = "hearth-workspace-ui-\(UUID())"
                    let defaults = UserDefaults(suiteName: suite)!
                    defer { defaults.removePersistentDomain(forName: suite) }
                    let flow = FirstLaunchFlow(defaults: defaults)
                    await flow.prepare { _ in .ready("synthetic:model") }
                    flow.showConnections()
                    await flow.checkConnections { _, request in
                        precondition(!request)
                        return .pending
                    }
                    flow.finish()
                    ready = flow.stage == .chat
                }
            }
        }
        .defaultSize(width: 920, height: 640)
    }
}
