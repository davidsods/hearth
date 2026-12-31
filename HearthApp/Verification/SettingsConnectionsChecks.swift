import SwiftUI

@main @MainActor
struct SettingsConnectionsChecks {
    static func verifyRequests() {
        let navigation = SettingsNavigation()
        var windowOpen = false
        var creations = 0
        var presentations = 0
        var selections = 0
        func present() {
            presentations += 1
            if !windowOpen { creations += 1 }
            windowOpen = true
        }
        func select() {
            precondition(windowOpen && navigation.request == nil)
            selections += 1
        }

        for onboarding in [true, false] {
            let guidance = SettingsNavigation.guidance(available: false, onboarding: onboarding)
            precondition(guidance?.contains(onboarding ? "Setup wizard" : "System Settings") == true)
            navigation.openConnections(available: false, presentWorkspace: present)
            precondition(navigation.request == nil && presentations == 0)
        }
        precondition(SettingsNavigation.guidance(available: true, onboarding: false) == nil)

        navigation.openConnections(available: true, presentWorkspace: present)
        let first = navigation.request
        precondition(first != nil && creations == 1)
        navigation.consume(first, selectConnections: select)
        navigation.consume(first, selectConnections: select)
        precondition(selections == 1)

        navigation.openConnections(available: true, presentWorkspace: present)
        let second = navigation.request
        precondition(second != nil && first != second && presentations == 2 && creations == 1)
        navigation.consume(first, selectConnections: select)
        precondition(selections == 1 && navigation.request == second)
        navigation.consume(second, selectConnections: select)
        precondition(selections == 2)

        windowOpen = false
        present()
        navigation.consume(navigation.request, selectConnections: select)
        precondition(selections == 2 && creations == 2)
    }

    struct Fixture: Decodable {
        let prompt, reply, draft: String
        let sleepNotice: String?
        let noticeEnabled: Bool?
    }

    struct NoService: LaunchctlRunning {
        func capture(executable: String, arguments: [String]) throws -> String { "" }
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        verifyRequests()
        Task { @MainActor in
            do { try await verifyWindows() }
            catch { fatalError("Settings check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    static func verifyWindows() async throws {
        DaemonManager.launchctlRunner = NoService()
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let support = root.appendingPathComponent(UUID().uuidString)
        try FirstLocalChatHistory.write([.init(role: "user", content: fixture.prompt),
                                         .init(role: "assistant", content: fixture.reply)], to: support)
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                   guardRoot: nil, python: root, runtime: .init(enabled: { false }))
        store.load()
        store.setDraft(fixture.draft, in: support)
        let navigation = SettingsNavigation()
        var reads: [FirstLaunchConnection] = []
        var workspace: NSPanel?
        func panel(_ view: NSView) -> NSPanel {
            let window = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 760, height: 480),
                                 styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            window.ignoresMouseEvents = true
            window.alphaValue = 0
            window.contentView = view
            window.orderBack(nil)
            return window
        }
        func present() {
            guard workspace == nil else { return }
            workspace = panel(NSHostingView(rootView: MacWorkspace(store: store, navigation: navigation) {
                service, request in
                precondition(!request)
                reads.append(service)
                return .pending
            }))
        }
        var reveals = 0
        let settings = panel(NSHostingView(rootView: SettingsContent(
            available: true, onboarding: false, openConnections: {
                navigation.openConnections(available: true, presentWorkspace: present)
            }, perform: { precondition($0 == .openSettingsEnv); reveals += 1 }
        )))
        defer { workspace?.orderOut(nil); settings.orderOut(nil) }
        func buttons(_ node: NSView) -> [NSButton] {
            if let button = node as? NSButton { return [button] }
            return node.subviews.flatMap { buttons($0) }
        }
        func settle() async throws {
            try await Task.sleep(for: .milliseconds(550))
            precondition(store.chats.count == 1 && store.chats[0].draft == fixture.draft)
        }
        func ordered(_ window: NSPanel) -> [NSButton] {
            buttons(window.contentView!).sorted {
                $0.convert($0.bounds, to: nil).midY > $1.convert($1.bounds, to: nil).midY
            }
        }
        func revealFromAdvanced(_ window: NSPanel) async throws {
            try await settle()
            let advanced = ordered(window)
            precondition(advanced.count == 5)
            advanced[3].performClick(nil)
        }
        if let notice = fixture.sleepNotice, let enabled = fixture.noticeEnabled {
            try await verifySleepNotice(notice, enabled: enabled, root: root, support: support) {
                if workspace == nil { ordered(settings).first?.performClick(nil) }
                return workspace?.contentView
            }
            return
        }
        try await settle()
        let actions = ordered(settings)
        precondition(actions.count == 3)
        for turn in 1...2 {
            let previous = workspace
            reads.removeAll()
            actions[0].performClick(nil)
            try await settle()
            precondition(workspace != nil && (previous == nil || previous === workspace))
            precondition(navigation.request == nil && reads == FirstLaunchConnection.allCases)
            store.open(chat: "first", update: "fixture-\(turn)")
            precondition(store.target != nil)
            try await settle()
            precondition(store.target == nil)
        }
        precondition(reveals == 0)
        actions[1].performClick(nil)
        try await revealFromAdvanced(settings)
        precondition(reveals == 1 && navigation.request == nil)
        workspace?.orderOut(nil)
        workspace?.contentView = nil
        workspace = nil
        reads.removeAll()
        present()
        try await settle()
        precondition(reads.isEmpty && navigation.request == nil)

        for onboarding in [true, false] {
            let unavailable = panel(NSHostingView(rootView: SettingsContent(
                available: false, onboarding: onboarding,
                openConnections: { fatalError("Unavailable route") }, perform: { precondition($0 == .openSettingsEnv); reveals += 1 }
            )))
            defer { unavailable.orderOut(nil) }
            try await settle()
            let remaining = ordered(unavailable)
            precondition(remaining.count == 2)
            remaining[0].performClick(nil)
            try await revealFromAdvanced(unavailable)
        }
        precondition(reveals == 3 && navigation.request == nil)
    }

    // Ask only for this process's accessibility tree. Keep the main thread free to service the query.
    nonisolated static func connectionContent() -> [String] {
        var content: [String] = []
        func visit(_ element: AXUIElement) {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            switch attribute("AXRole") as? String {
            case "AXStaticText":
                content.append(attribute("AXValue") as? String ?? "")
            case "AXButton":
                let label = attribute("AXDescription") as? String ?? ""
                content.append(label.isEmpty ? attribute("AXTitle") as? String ?? "" : label)
            default: break
            }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] { visit(child) }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return content
    }

    static func verifySleepNotice(_ notice: String, enabled: Bool, root: URL, support: URL,
                                  openConnections: () -> NSView?) async throws {
        let paths = HearthPaths(support: support)
        try FileManager.default.createDirectory(at: paths.dataDirectory, withIntermediateDirectories: true)
        try Data("HEARTH_NB_TELEGRAM_PAIRING=true\n".utf8).write(to: paths.envFile)
        try Data(#"{"botId":42,"username":"synthetic_hearth_bot"}"#.utf8)
            .write(to: paths.dataDirectory.appendingPathComponent("telegram-link-bot.json"))

        let data = HearthPaths.shared.dataDirectory.resolvingSymlinksInPath()
        precondition(data.path.hasPrefix(root.resolvingSymlinksInPath().path + "/"))
        try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
        let defaults = UserDefaults(suiteName: "hea722-\(UUID())")!
        defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true,
                                     HearthEngineStore.userDefaultsKey: "nb"])
        DaemonManager.preferences = defaults
        let launchctl = FakeLaunchctlRunner()
        launchctl.responses["gui/\(getuid())/com.hearth.nb"] = "pid = 42"
        DaemonManager.launchctlRunner = launchctl

        func expectNotice(in pane: String) async throws {
            let clock = ContinuousClock()
            let deadline = clock.now.advanced(by: .seconds(5))
            var content: [String] = []
            repeat {
                if openConnections() != nil { content = await Task.detached { connectionContent() }.value }
                if content.contains(where: { $0.contains(pane) }),
                   let link = content.firstIndex(of: "Link Telegram") {
                    let noticePosition = content.firstIndex(of: notice)
                    if enabled ? (noticePosition.map { $0 < link } == true) : noticePosition == nil { return }
                }
                try await Task.sleep(for: .milliseconds(50))
            } while clock.now < deadline
            preconditionFailure("Expected Telegram setup in \(pane) with sleep notice enabled=\(enabled), saw \(content)")
        }

        try await expectNotice(in: "Access controls unavailable")
        let marker = data.appendingPathComponent("connection-scopes-runtime.json")
        try JSONEncoder().encode(["42", data.appendingPathComponent("fictional.sqlite").path])
            .write(to: marker, options: .atomic)
        try await expectNotice(in: "macOS grants full Calendar access")
        try FileManager.default.removeItem(at: marker)
        try await expectNotice(in: "Access controls unavailable")
    }
}
