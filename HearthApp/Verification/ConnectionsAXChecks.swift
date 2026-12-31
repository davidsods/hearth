import AppKit
import SwiftUI

@main @MainActor
struct ConnectionsAXChecks {
    struct Fixture: Decodable {
        let title, reply: String
        let mixed, fallback, connect: [String]?
        let engineRecovery: EngineRecovery?
        let files: Files?
        let calendarEmail: CalendarEmail?
        let defaultRows: DefaultRows?

        struct DefaultRows: Decodable {
            let wholeServiceFlag, personalSourcesFlag: String
        }

        struct CalendarEmail: Decodable {
            let flag, calendarDenied, emailCancelled: String
        }

        struct EngineRecovery: Decodable {
            let flag, stopped, waiting, failed: String
            let notificationsFlag: String?
            let syntheticDefaults: Bool?
        }
        let personalSources: PersonalSources?

        struct PersonalSources: Decodable {
            let flag: String
        }

        struct Files: Decodable {
            let flag, disconnected, connected, denied, cancelled: String
        }
    }

    struct NoService: LaunchctlRunning {
        func capture(executable: String, arguments: [String]) throws -> String { "" }
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("AX check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    // Ask AX for this process only. Leave the main thread free to service the request.
    nonisolated static func inspect() -> [String] {
        var texts: [String] = []
        func visit(_ element: AXUIElement) {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            let role = attribute("AXRole") as? String
            let label = attribute("AXDescription") as? String ?? ""
            if role == "AXStaticText" {
                let value = attribute("AXValue") as? String ?? ""
                texts.append(label + "=" + value)
            }
            if role == "AXButton" || role == "AXLink" {
                let actions = { () -> CFArray? in
                    var names: CFArray?
                    AXUIElementCopyActionNames(element, &names)
                    return names
                }() as? [String] ?? []
                texts.append("\(role!):" + (label.isEmpty ? attribute("AXTitle") as? String ?? "" : label) +
                             (actions.contains("AXPress") ? "" : " (no press)"))
            }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                visit(child)
            }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return texts
    }

    // Press a native button by its VoiceOver label through AppKit's accessibility action, as VoiceOver and keyboard users do.
    // SwiftUI's nodes only implement the informal accessibility methods, so read them by name.
    static func press(_ label: String, role: NSAccessibility.Role = .button, in node: NSObject) -> Bool {
        if node.value(forKey: "accessibilityRole") as? String == role.rawValue,
           node.value(forKey: "accessibilityLabel") as? String == label {
            _ = node.perform(NSSelectorFromString("accessibilityPerformPress"))
            return true
        }
        return (node.value(forKey: "accessibilityChildren") as? [NSObject] ?? []).contains { press(label, role: role, in: $0) }
    }

    static func find(_ label: String, role: NSAccessibility.Role = .button, in node: NSObject) -> NSObject? {
        if node.value(forKey: "accessibilityRole") as? String == role.rawValue,
           node.value(forKey: "accessibilityLabel") as? String == label { return node }
        for child in node.value(forKey: "accessibilityChildren") as? [NSObject] ?? [] {
            if let found = find(label, role: role, in: child) { return found }
        }
        return nil
    }

    static func verify() async throws {
        DaemonManager.launchctlRunner = NoService()
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        if fixture.engineRecovery != nil || fixture.files != nil || fixture.personalSources != nil ||
            fixture.calendarEmail != nil || fixture.defaultRows != nil {
            // Materialize SwiftUI's accessibility nodes without a round trip through the AX server.
            NSApplication.shared.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))
        }
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        // Connect phases are separate launches that share one support folder.
        let phase = CommandLine.arguments.count > 2 ? CommandLine.arguments[2] : "first"
        let support = root.appendingPathComponent(fixture.connect == nil ? UUID().uuidString : "hea604-support")
        try FirstLocalChatHistory.write([.init(role: "user", content: fixture.title),
                                         .init(role: "assistant", content: fixture.reply)], to: support)
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                   guardRoot: nil, python: root, runtime: .init(enabled: { false }))
        var reads: [FirstLaunchConnection] = []
        var simulated: [FirstLaunchConnection: FirstLaunchOutcome] = [:]
        var pauseEmail = false
        var resumeEmail: CheckedContinuation<Void, Never>?
        var requests: [FirstLaunchConnection] = []
        var granting: FirstLaunchOutcome?
        var pauseRequest = false
        var resumeRequest: CheckedContinuation<Void, Never>?
        var opened: [URL] = []
        var chosenFolders: [URL]?
        var folderRequests = 0
        var personalRequests: [PersonalConnection] = []
        var notesPermission: FirstLaunchOutcome = .denied
        func makeView() -> NSHostingView<AnyView> {
            NSHostingView(rootView: AnyView(MacWorkspace(store: store, chooseFolders: {
                folderRequests += 1
                return chosenFolders
            }, requestPersonalPermission: { source in
                personalRequests.append(source)
                // Contacts already has access. Only an explicit Connect may use that grant.
                return source == .contacts ? .connected : notesPermission
            }) { service, request in
                if request {
                    // Only the Connect button may ask macOS; the answer persists like a real grant.
                    precondition(granting != nil && (service == .notifications ||
                                 ((fixture.calendarEmail != nil || fixture.defaultRows != nil) &&
                                  (service == .calendar || service == .email))), "Inspecting Connections must never request access")
                    requests.append(service)
                    if pauseRequest { await withCheckedContinuation { resumeRequest = $0 } }
                    simulated[service] = granting
                    return granting!
                }
                reads.append(service)
                if service == .email && pauseEmail {
                    await withCheckedContinuation { resumeEmail = $0 }
                }
                return simulated[service] ?? .pending
            }.environment(\.openURL, OpenURLAction { opened.append($0); return .handled })))
        }
        let view = makeView()
        // A normal window, like the workspace, so keyboard navigation matches the app.
        let window = NSWindow(contentRect: NSRect(x: -30000, y: -30000, width: 760, height: 480),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.ignoresMouseEvents = true
        window.alphaValue = 0
        window.contentView = view
        window.orderBack(nil)
        defer { window.orderOut(nil) }
        func settle() async throws {
            try await Task.sleep(for: .milliseconds(450))
            view.layoutSubtreeIfNeeded()
        }
        try await settle()
        func buttons(_ node: NSView) -> [NSButton] {
            if let button = node as? NSButton { return [button] }
            return node.subviews.flatMap { buttons($0) }
        }
        let names = ["Calendar", "Email", "Files", "Notifications"]
        func check(_ statuses: [String]) async {
            let texts = await Task.detached { inspect() }.value
            let rows = texts.filter { text in names.contains { text.hasPrefix($0 + "=") } }
            let expected = zip(names, statuses).map { $0 + "=" + $1 }
            precondition(rows == expected, "Unexpected AX rows: \(texts)")
            print("AX rows", rows)
        }
        func navigate(connections: Bool) async throws {
            // The release fixture has New Chat, one seeded chat, and Connections in the rail.
            // The sidebar header also has a narrow icon button; the rail rows are the wide ones.
            let rail = buttons(view).filter { let frame = $0.convert($0.bounds, to: nil); return frame.maxX < 206 && frame.width > 100 }
            precondition(rail.count == 3)
            reads.removeAll()
            rail[connections ? 2 : 1].performClick(nil)
            try await settle()
        }
        func attribute(_ name: String, of node: NSObject) -> Any? {
            let selector = NSSelectorFromString(name)
            guard node.responds(to: selector) else { return nil }
            return node.perform(selector)?.takeUnretainedValue()
        }

        func accessibilityText(_ node: NSObject) -> [String] {
            let role = attribute("accessibilityRole", of: node) as? String
            let label = attribute("accessibilityLabel", of: node) as? String ?? ""
            let children = attribute("accessibilityChildren", of: node) as? [NSObject] ?? []
            var lines: [String] = []
            if role == "AXStaticText" {
                let value = attribute("accessibilityValue", of: node)
                let text = (value as? NSAttributedString)?.string ?? (value as? String) ?? ""
                lines.append(label + "=" + text)
            } else if let role {
                let title = attribute("accessibilityTitle", of: node) as? String ?? ""
                let cannotPress = (role == "AXButton" || role == "AXLink") &&
                    (!node.responds(to: NSSelectorFromString("accessibilityPerformPress")) ||
                     (node.responds(to: NSSelectorFromString("isAccessibilityEnabled")) &&
                      node.value(forKey: "accessibilityEnabled") as? Bool == false))
                lines.append(role + ":" + (label.isEmpty ? title : label) + (cannotPress ? " (no press)" : ""))
            }
            return lines + children.flatMap(accessibilityText)
        }

        if let recovery = fixture.engineRecovery {
            let data = HearthPaths.shared.dataDirectory.resolvingSymlinksInPath()
            precondition(data.path.hasPrefix(root.resolvingSymlinksInPath().path + "/"))
            try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
            let marker = data.appendingPathComponent("connection-scopes-runtime.json")
            let defaults = UserDefaults(suiteName: "hea787-\(UUID())")!
            defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true,
                                         HearthEngineStore.userDefaultsKey: "nb"])
            DaemonManager.preferences = defaults
            let fake = FakeLaunchctlRunner()
            DaemonManager.launchctlRunner = fake
            let service = "gui/\(getuid())/com.hearth.nb"
            simulated = [.calendar: .denied, .email: .denied]
            func expect(_ wanted: [String], absent: [String] = [], seconds: Int = 5) async throws {
                let deadline = ContinuousClock.now + .seconds(seconds)
                var pane = ""
                repeat {
                    // SwiftUI can update the scroll layout while supplying accessibility children.
                    // Read them on the main actor so this poll does not block on an AX round trip.
                    view.layoutSubtreeIfNeeded()
                    pane = accessibilityText(view).joined(separator: " ")
                    if wanted.allSatisfy(pane.contains) && !absent.contains(where: pane.contains) { return }
                    try await Task.sleep(for: .milliseconds(150))
                } while ContinuousClock.now < deadline
                preconditionFailure("Expected \(wanted), absent \(absent), saw \(pane)")
            }
            let retry = "AXButton:Retry"
            let start = "AXButton:Start Hearth"
            let managed = "macOS grants full Calendar access"
            let preferences = UserDefaults.standard
            if let notificationsFlag = recovery.notificationsFlag {
                // Exercise the rollout in this disposable profile while production defaults await approval.
                if recovery.syntheticDefaults == true {
                    preferences.register(defaults: [recovery.flag: true, notificationsFlag: true])
                }
                try await navigate(connections: true)
                try await expect([recovery.stopped, retry, start], absent: [managed])
                try await navigate(connections: false)
                preferences.set(false, forKey: recovery.flag)
            }
            try await navigate(connections: true)
            try await expect([recovery.stopped, retry], absent: [start, managed])
            try await navigate(connections: false)
            if recovery.notificationsFlag == nil {
                preferences.register(defaults: [recovery.flag: true])
            } else {
                preferences.removeObject(forKey: recovery.flag)
            }
            try await navigate(connections: true)
            try await expect([recovery.stopped, retry, start], absent: [managed])
            precondition(press("Start Hearth", in: view))
            try await expect([recovery.failed, retry], absent: [managed])
            precondition(!FileManager.default.fileExists(atPath: marker.path))

            // Launchd now reports a live process with a stale marker. Clicking Retry checks it right away.
            let pid = String(getpid())
            fake.responses[service] = "pid = \(pid)"
            let database = data.appendingPathComponent("fictional.sqlite").path
            try JSONEncoder().encode(["0", database]).write(to: marker, options: .atomic)
            precondition(press("Retry", in: view))
            try await expect([recovery.waiting, retry], absent: [recovery.failed, start, managed], seconds: 2)

            // The existing refresh observes the matching runtime marker without another press.
            if recovery.notificationsFlag != nil { preferences.set(false, forKey: recovery.flag) }
            try JSONEncoder().encode([pid, database]).write(to: marker, options: .atomic)
            try await expect([managed], absent: [retry, start])
            precondition(requests.isEmpty && personalRequests.isEmpty && folderRequests == 0)
            if let notificationsFlag = recovery.notificationsFlag {
                let disconnected = "Notifications=Disconnected"
                let connected = "Notifications=Connected"
                let connect = "AXButton:Connect Notifications"
                let disconnect = "AXButton:Disconnect Notifications"
                let denied = "macOS blocked notifications for Hearth."
                func saved() -> Bool { ConnectionScopes.load(in: support).notifications }

                // The Start Hearth rollback still allows notification connections after recovery.
                try await expect([disconnected, connect], absent: [disconnect])
                simulated[.notifications] = .denied
                NotificationCenter.default.post(name: NSApplication.didBecomeActiveNotification, object: NSApplication.shared)
                try await expect([disconnected, connect, denied])
                try await navigate(connections: false)
                try await navigate(connections: true)
                try await expect([disconnected, connect, denied])
                precondition(requests.isEmpty && !saved(), "Opening, refreshing or reopening requested authorization or saved a preference")

                simulated[.notifications] = .pending
                try await navigate(connections: false)
                try await navigate(connections: true)
                try await expect([disconnected, connect], absent: [denied])
                granting = .denied
                precondition(press("Connect Notifications", in: view))
                try await expect([disconnected, denied], absent: [disconnect])
                precondition(requests == [.notifications] && !saved(), "Denial should leave Notifications disconnected after one request")

                granting = .connected
                precondition(press("Connect Notifications", in: view))
                try await expect([connected, disconnect], absent: [connect, denied])
                precondition(requests == [.notifications, .notifications] && saved(), "Grant should save after one more request")
                try await navigate(connections: false)
                try await navigate(connections: true)
                try await expect([connected, disconnect], absent: [connect])
                precondition(press("Disconnect Notifications", in: view))
                try await expect([disconnected, connect], absent: [disconnect])
                try await navigate(connections: false)
                try await navigate(connections: true)
                try await expect([disconnected, connect], absent: [disconnect])
                precondition(requests == [.notifications, .notifications] && !saved(), "Disconnect should clear the saved preference without requesting authorization")

                try await navigate(connections: false)
                preferences.removeObject(forKey: recovery.flag)
                preferences.set(false, forKey: notificationsFlag)
                try await navigate(connections: true)
                try await expect([managed], absent: [connect, disconnect])
                try await navigate(connections: false)
                fake.responses.removeValue(forKey: service)
                try await navigate(connections: true)
                try await expect([recovery.stopped, start, retry], absent: [managed])
            }
            return
        }
        if fixture.files != nil || fixture.personalSources != nil || fixture.calendarEmail != nil || fixture.defaultRows != nil {
            let fm = FileManager.default
            let data = HearthPaths.shared.dataDirectory.resolvingSymlinksInPath()
            precondition(data.path.hasPrefix(root.resolvingSymlinksInPath().path + "/"))
            try fm.createDirectory(at: data, withIntermediateDirectories: true)
            let defaults = UserDefaults(suiteName: "hea715-\(UUID())")!
            defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true,
                                         HearthEngineStore.userDefaultsKey: "nb"])
            DaemonManager.preferences = defaults
            let fake = FakeLaunchctlRunner()
            fake.responses["gui/\(getuid())/com.hearth.nb"] = "pid = \(getpid())"
            DaemonManager.launchctlRunner = fake
            let database = data.appendingPathComponent("synthetic-index.sqlite")
            let indexContents = Data("synthetic index contents".utf8)
            try indexContents.write(to: database)
            try JSONEncoder().encode([String(getpid()), database.path])
                .write(to: data.appendingPathComponent("connection-scopes-runtime.json"))
            if let flags = fixture.defaultRows {
                let preferences = UserDefaults.standard
                let arguments = preferences.volatileDomain(forName: UserDefaults.argumentDomain)
                defer { preferences.setVolatileDomain(arguments, forName: UserDefaults.argumentDomain) }
                for key in [flags.wholeServiceFlag, flags.personalSourcesFlag] {
                    precondition(preferences.object(forKey: key) == nil, "Expected unset preference: \(key)")
                }
                let wholeServices = ["Files", "Calendar", "Email"]
                let personalServices = ["Contacts", "Apple Notes"]
                let services = wholeServices + personalServices
                let scopesFile = ConnectionScopes.file(in: support)
                func labels(_ names: [String], connected: Bool = false) -> [String] {
                    names.flatMap {
                        ["\($0)=\(connected ? "Connected" : "Disconnected")",
                         "AXButton:\(connected ? "Disconnect" : "Connect") \($0)"]
                    }
                }
                func expect(_ wanted: [String], absent: [String] = []) async {
                    let deadline = ContinuousClock.now + .seconds(5)
                    var seen: [String] = []
                    repeat {
                        view.layoutSubtreeIfNeeded()
                        seen = accessibilityText(view)
                        if wanted.allSatisfy({ w in seen.contains { $0.contains(w) } }) &&
                            absent.allSatisfy({ a in !seen.contains { $0.contains(a) } }) { return }
                        await Task.yield()
                    } while ContinuousClock.now < deadline
                    preconditionFailure("Wanted \(wanted) without \(absent), saw \(seen)")
                }
                func noRequests() {
                    precondition(requests.isEmpty && personalRequests.isEmpty && folderRequests == 0)
                }

                notesPermission = .connected
                granting = .connected
                let folder = root.appendingPathComponent("Projects")
                try fm.createDirectory(at: folder, withIntermediateDirectories: true)
                chosenFolders = [folder]

                try await navigate(connections: true)
                await expect(labels(services), absent: services.flatMap { ["Disconnect " + $0, "Connect " + $0 + " (no press)"] })
                noRequests()

                // Check the default layout first so the old layout cannot enumerate real OS catalogs.
                simulated = [.files: .connected, .calendar: .connected, .email: .connected]
                try await navigate(connections: false)
                try await navigate(connections: true)
                await expect(labels(services))
                noRequests()
                reads.removeAll()
                NotificationCenter.default.post(name: NSApplication.didBecomeActiveNotification, object: nil)
                let deadline = ContinuousClock.now + .seconds(2)
                while !reads.contains(.notifications) && ContinuousClock.now < deadline { await Task.yield() }
                precondition(reads.contains(.notifications), "Connections did not refresh")
                await expect(labels(services))
                noRequests()
                precondition(!fm.fileExists(atPath: scopesFile.path), "Opening Connections saved a choice")

                for (index, name) in services.enumerated() {
                    precondition(press("Connect " + name, in: view), "Cannot press Connect \(name)")
                    await expect(labels([name], connected: true), absent: ["AXButton:Connect " + name])
                    precondition(folderRequests == 1 && requests == Array([FirstLaunchConnection.calendar, .email].prefix(index)) &&
                                 personalRequests == Array([PersonalConnection.contacts, .appleNotes].prefix(max(0, index - 2))),
                                 "Connect \(name) used the wrong permission or chooser")
                }
                try await navigate(connections: false)
                try await navigate(connections: true)
                await expect(labels(services, connected: true))
                let saved = ConnectionScopes.load(in: support)
                precondition(saved.folders.map(\.path) == [folder.resolvingSymlinksInPath().path] &&
                             saved.calendarChoice?.wholeServiceEnabled == true && saved.emailChoice?.wholeServiceEnabled == true &&
                             saved.contacts == true && saved.appleNotes == true)

                for name in services {
                    precondition(press("Disconnect " + name, in: view))
                    await expect(labels([name]), absent: ["AXButton:Disconnect " + name])
                }
                try await navigate(connections: false)
                try await navigate(connections: true)
                await expect(labels(services))
                let disconnected = ConnectionScopes.load(in: support)
                precondition(disconnected.folders.isEmpty && disconnected.calendarChoice == nil &&
                             disconnected.emailChoice == nil && disconnected.contacts == nil && disconnected.appleNotes == nil)

                // The legacy pickers must use synthetic denied statuses to avoid the real OS catalogs.
                simulated = [.calendar: .denied, .email: .denied]
                try await navigate(connections: false)
                preferences.setVolatileDomain(arguments.merging([flags.wholeServiceFlag: false]) { _, value in value },
                                              forName: UserDefaults.argumentDomain)
                try await navigate(connections: true)
                await expect(["Change Folders", "Calendar ·", "Email ·"] + labels(personalServices),
                             absent: wholeServices.map { "Connect " + $0 })

                try await navigate(connections: false)
                preferences.setVolatileDomain(arguments.merging([flags.personalSourcesFlag: false]) { _, value in value },
                                              forName: UserDefaults.argumentDomain)
                try await navigate(connections: true)
                await expect(labels(wholeServices), absent: ["Change Folders", "Calendar ·", "Email ·",
                                                             "Contacts=", "Apple Notes=", "Connect Contacts", "Connect Apple Notes"])
                precondition(folderRequests == 1 && requests == [.calendar, .email] &&
                             personalRequests == [.contacts, .appleNotes])
                return
            }
            simulated = [.calendar: .denied, .email: .denied]
            var seeded = ConnectionScopes()
            seeded.calendar = .init(id: "synthetic-calendar", label: "Work")
            seeded.email = .init(account: "synthetic-account", label: "Work", path: ["Inbox"])
            seeded.notifications = true
            try seeded.save(in: support)
            let scopesFile = ConnectionScopes.file(in: support)
            let original = try Data(contentsOf: scopesFile)
            if let services = fixture.calendarEmail {
                func expect(_ wanted: [String], absent: [String] = []) async throws {
                    let deadline = ContinuousClock.now + .seconds(6)
                    var seen: [String] = []
                    repeat {
                        view.layoutSubtreeIfNeeded()
                        // SwiftUI may update scroll layout while fetching AX children.
                        // Read those nodes on the main thread so AppKit can acquire its layout lock.
                        seen = accessibilityText(view)
                        if wanted.allSatisfy({ w in seen.contains { $0.contains(w) } }) &&
                            absent.allSatisfy({ a in !seen.contains { $0.contains(a) } }) { return }
                        await Task.yield()
                    } while ContinuousClock.now < deadline
                    preconditionFailure("Wanted \(wanted) without \(absent), saw \(seen)")
                }

                try await navigate(connections: true)
                precondition(UserDefaults.standard.object(forKey: services.flag) == nil)
                try await expect(["Calendar=Disconnected", "Email=Disconnected",
                                  "AXButton:Connect Calendar", "AXButton:Connect Email"],
                                 absent: ["Calendar ·", "Email ·", "Disconnect Calendar", "Disconnect Email"])
                precondition(requests.isEmpty)
                reads.removeAll()
                NotificationCenter.default.post(name: NSApplication.didBecomeActiveNotification, object: nil)
                let refreshDeadline = ContinuousClock.now + .seconds(2)
                while !reads.contains(.notifications) && ContinuousClock.now < refreshDeadline { await Task.yield() }
                precondition(reads.contains(.notifications) && !reads.contains(.calendar) && !reads.contains(.email))
                precondition(requests.isEmpty)
                let afterRefresh = try Data(contentsOf: scopesFile)
                precondition(afterRefresh == original)

                for (service, outcome, guidance): (FirstLaunchConnection, FirstLaunchOutcome, String) in [
                    (.calendar, .denied, services.calendarDenied), (.email, .skipped, services.emailCancelled)
                ] {
                    granting = outcome
                    let settings = "Open \(service.title) Access in System Settings"
                    precondition(Self.press("Connect \(service.title)", in: view))
                    try await expect(["\(service.title)=Disconnected", guidance, "AXLink:" + settings])
                    precondition(Self.press(settings, role: .link, in: view))
                    let deadline = ContinuousClock.now + .seconds(2)
                    let count = service == .calendar ? 1 : 2
                    while opened.count < count && ContinuousClock.now < deadline { await Task.yield() }
                    let pane = service == .calendar ? "Privacy_Calendars" : "Privacy_Automation"
                    precondition(opened.last?.absoluteString == "x-apple.systempreferences:com.apple.preference.security?" + pane)
                    let unchanged = try Data(contentsOf: scopesFile)
                    precondition(unchanged == original)
                }

                func saved() throws -> [String: Any] {
                    try JSONSerialization.jsonObject(with: Data(contentsOf: scopesFile)) as! [String: Any]
                }
                granting = .connected
                pauseRequest = true
                precondition(Self.press("Connect Calendar", in: view))
                let permissionDeadline = ContinuousClock.now + .seconds(2)
                while resumeRequest == nil && ContinuousClock.now < permissionDeadline { await Task.yield() }
                precondition(resumeRequest != nil)
                let marker = data.appendingPathComponent("connection-scopes-runtime.json")
                let verifiedMarker = try Data(contentsOf: marker)
                try JSONEncoder().encode(["43", database.path]).write(to: marker, options: .atomic)
                pauseRequest = false
                resumeRequest?.resume()
                resumeRequest = nil
                try await expect(["Calendar=Disconnected", "Hearth couldn’t verify access controls."])
                let afterEngineLoss = try Data(contentsOf: scopesFile)
                precondition(afterEngineLoss == original)
                try verifiedMarker.write(to: marker, options: .atomic)
                try await navigate(connections: false)
                try await navigate(connections: true)
                try await expect(["Calendar=Disconnected", "AXButton:Connect Calendar"])
                precondition(Self.press("Connect Calendar", in: view))
                try await expect(["Calendar=Connected", "AXButton:Disconnect Calendar"], absent: ["AXButton:Connect Calendar"])
                let calendarOnly = try saved()
                precondition(calendarOnly["calendar"] as? Bool == true)
                precondition((calendarOnly["email"] as? [String: Any])?["account"] as? String == "synthetic-account")
                precondition(Self.press("Connect Email", in: view))
                try await expect(["Email=Connected", "AXButton:Disconnect Email"], absent: ["AXButton:Connect Email"])
                try await navigate(connections: false)
                try await navigate(connections: true)
                try await expect(["Calendar=Connected", "Email=Connected"])
                let both = try saved()
                precondition(both["calendar"] as? Bool == true && both["email"] as? Bool == true)
                precondition(Self.press("Disconnect Calendar", in: view))
                try await expect(["Calendar=Disconnected", "Email=Connected"], absent: ["AXButton:Disconnect Calendar"])
                let emailOnly = try saved()
                precondition(emailOnly["calendar"] == nil && emailOnly["email"] as? Bool == true)
                precondition(Self.press("Disconnect Email", in: view))
                try await navigate(connections: false)
                try await navigate(connections: true)
                try await expect(["Calendar=Disconnected", "Email=Disconnected",
                                  "AXButton:Connect Calendar", "AXButton:Connect Email"], absent: ["AXButton:Disconnect"])
                let disconnected = try saved()
                precondition(disconnected["calendar"] == nil && disconnected["email"] == nil)
                precondition(disconnected["notifications"] as? Bool == true)
                let retainedIndex = try Data(contentsOf: database)
                precondition(retainedIndex == indexContents)
                precondition(requests == [.calendar, .email, .calendar, .calendar, .email])
                return
            }
            if let personalSources = fixture.personalSources {
                let contacts = "Contacts", notes = "Apple Notes"
                let marker = data.appendingPathComponent("connection-scopes-runtime.json")
                let readyMarker = try Data(contentsOf: marker)
                precondition(UserDefaults.standard.object(forKey: personalSources.flag) == nil)
                func expect(_ wanted: [String], absent: [String] = []) async {
                    let deadline = ContinuousClock.now + .seconds(5)
                    var seen: [String] = []
                    repeat {
                        view.layoutSubtreeIfNeeded()
                        seen = accessibilityText(view)
                        if wanted.allSatisfy({ w in seen.contains { $0.contains(w) } }) &&
                            absent.allSatisfy({ a in !seen.contains { $0.contains(a) } }) { return }
                        await Task.yield()
                    } while ContinuousClock.now < deadline
                    preconditionFailure("Wanted \(wanted) without \(absent), saw \(seen)")
                }
                func checkSaved(contacts: Bool, notes: Bool) throws {
                    var saved = try JSONSerialization.jsonObject(with: Data(contentsOf: scopesFile)) as! [String: Any]
                    for (key, expected) in [("contacts", contacts), ("apple_notes", notes)] {
                        let value = saved.removeValue(forKey: key)
                        if expected {
                            guard let number = value as? NSNumber else { preconditionFailure("Missing \(key)") }
                            precondition(CFGetTypeID(number) == CFBooleanGetTypeID() && number.boolValue)
                        } else { precondition(value == nil) }
                    }
                    let baseline = try JSONSerialization.jsonObject(with: original) as! NSDictionary
                    precondition(baseline.isEqual(to: saved), "An unrelated choice changed")
                }
                let connectContacts = "Connect Contacts", connectNotes = "Connect Apple Notes"
                let disconnectContacts = "Disconnect Contacts", disconnectNotes = "Disconnect Apple Notes"
                try Data("[]".utf8).write(to: marker, options: .atomic)
                try await navigate(connections: true)
                await expect(["Hearth’s engine is running and is still checking your saved access choices."], absent: [connectContacts, connectNotes])
                try readyMarker.write(to: marker, options: .atomic)
                await expect([contacts + "=Disconnected", notes + "=Disconnected",
                              "AXButton:" + connectContacts, "AXButton:" + connectNotes],
                             absent: [connectContacts + " (no press)", connectNotes + " (no press)"])
                try checkSaved(contacts: false, notes: false)

                precondition(personalRequests.isEmpty, "Opening Connections requested access")
                precondition(Self.press(connectNotes, in: view))
                await expect([notes + "=Disconnected", "macOS denied access to Apple Notes."])
                try checkSaved(contacts: false, notes: false)

                try Data("invalid saved choices".utf8).write(to: scopesFile, options: .atomic)
                precondition(Self.press(connectContacts, in: view))
                await expect([contacts + "=Disconnected", "Hearth couldn’t save the connection change."])
                let failedSave = try Data(contentsOf: scopesFile)
                precondition(failedSave == Data("invalid saved choices".utf8))
                try original.write(to: scopesFile, options: .atomic)

                precondition(Self.press(connectContacts, in: view))
                await expect([contacts + "=Connected", "AXButton:" + disconnectContacts, notes + "=Disconnected"])
                try checkSaved(contacts: true, notes: false)
                notesPermission = .connected
                precondition(Self.press(connectNotes, in: view))
                await expect([notes + "=Connected", "AXButton:" + disconnectNotes])
                try checkSaved(contacts: true, notes: true)

                try await navigate(connections: false)
                try await navigate(connections: true)
                await expect([contacts + "=Connected", notes + "=Connected"])
                precondition(Self.press(disconnectContacts, in: view))
                await expect([contacts + "=Disconnected", notes + "=Connected", "AXButton:" + connectContacts])
                try checkSaved(contacts: false, notes: true)
                precondition(Self.press(disconnectNotes, in: view))
                await expect([contacts + "=Disconnected", notes + "=Disconnected", "AXButton:" + connectNotes])
                try checkSaved(contacts: false, notes: false)
                precondition(personalRequests == [.appleNotes, .contacts, .contacts, .appleNotes])
                return
            }
            guard let files = fixture.files else { preconditionFailure("Missing Files fixture") }
            let folder = root.appendingPathComponent("Projects")
            let denied = root.appendingPathComponent("Denied")
            try fm.createDirectory(at: folder, withIntermediateDirectories: true)
            try fm.createDirectory(at: denied, withIntermediateDirectories: true,
                                   attributes: [.posixPermissions: 0])
            defer { try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: denied.path) }

            let connect = "Connect Files", disconnect = "Disconnect Files"
            let settings = "Open Files Access in System Settings"
            func expect(_ wanted: [String], absent: [String] = []) async throws {
                let deadline = ContinuousClock.now + .seconds(6)
                var seen: [String] = []
                repeat {
                    view.layoutSubtreeIfNeeded()
                    seen = accessibilityText(view)
                    if wanted.allSatisfy({ w in seen.contains { $0.contains(w) } }) &&
                        absent.allSatisfy({ a in !seen.contains { $0.contains(a) } }) { return }
                    await Task.yield()
                } while ContinuousClock.now < deadline
                preconditionFailure("Wanted \(wanted) without \(absent), saw \(seen)")
            }
            func verifySaved(_ paths: [String]) {
                let saved = ConnectionScopes.load(in: support)
                precondition(saved.folders.map(\.path) == paths)
                precondition(saved.calendar == seeded.calendar && saved.email == seeded.email && saved.notifications)
            }

            precondition(UserDefaults.standard.object(forKey: files.flag) == nil)
            try await navigate(connections: true)
            try await expect(["Files=" + files.disconnected, "AXButton:" + connect],
                             absent: ["Change Folders", disconnect, connect + " (no press)"])
            precondition(folderRequests == 0)

            chosenFolders = [folder, denied]
            precondition(Self.press(connect, in: view))
            try await expect(["Files=" + files.disconnected, files.denied, "AXLink:" + settings])
            precondition(Self.press(settings, role: .link, in: view))
            let linkDeadline = ContinuousClock.now + .seconds(2)
            while opened.isEmpty && ContinuousClock.now < linkDeadline { await Task.yield() }
            precondition(opened == [FirstLaunchConnection.files.settingsURL])
            let afterDenial = try Data(contentsOf: scopesFile)
            precondition(afterDenial == original && folderRequests == 1)

            chosenFolders = nil
            precondition(Self.press(connect, in: view))
            try await expect(["Files=" + files.disconnected, files.cancelled, "AXButton:" + connect], absent: [settings, files.denied])
            let afterCancellation = try Data(contentsOf: scopesFile)
            precondition(afterCancellation == original && folderRequests == 2)

            chosenFolders = [folder]
            precondition(Self.press(connect, in: view))
            let path = folder.resolvingSymlinksInPath().path
            try await expect(["Files=" + files.connected, "AXButton:" + disconnect, path], absent: ["AXButton:" + connect])
            verifySaved([path])
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect(["Files=" + files.connected, "AXButton:" + disconnect])
            precondition(folderRequests == 3)
            precondition(Self.press(disconnect, in: view))
            try await expect(["Files=" + files.disconnected, "AXButton:" + connect], absent: [disconnect, path])
            verifySaved([])
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect(["Files=" + files.disconnected, "AXButton:" + connect], absent: [disconnect])
            let indexAfterDisconnect = try Data(contentsOf: database)
            precondition(indexAfterDisconnect == indexContents && folderRequests == 3)
            return
        }
        if let connect = fixture.connect {
            // This Notifications journey also exercises the legacy Files selection.
            let arguments = UserDefaults.standard.volatileDomain(forName: UserDefaults.argumentDomain)
            UserDefaults.standard.setVolatileDomain(
                arguments.merging([MacWorkspace.connectFilesFlag: false]) { _, value in value },
                forName: UserDefaults.argumentDomain)
            defer { UserDefaults.standard.setVolatileDomain(arguments, forName: UserDefaults.argumentDomain) }
            // connect: Disconnected and Connected row values, denial and cancellation guidance.
            precondition(connect.count == 4, "Missing expected Connect rows")
            let (off, on, denial, cancelled) = (connect[0], connect[1], connect[2], connect[3])
            simulated = [.calendar: .denied, .email: .denied, .notifications: .pending]
            let data = HearthPaths.shared.dataDirectory.resolvingSymlinksInPath()
            precondition(data.path.hasPrefix(root.resolvingSymlinksInPath().path + "/"))
            try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
            let defaults = UserDefaults(suiteName: "hea604-\(UUID())")!
            defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true,
                                         HearthEngineStore.userDefaultsKey: "nb"])
            DaemonManager.preferences = defaults
            let fake = FakeLaunchctlRunner()
            fake.responses["gui/\(getuid())/com.hearth.nb"] = "pid = \(getpid())"
            DaemonManager.launchctlRunner = fake
            func writeMarker(_ pid: String) throws {
                try JSONEncoder().encode([pid, data.appendingPathComponent("fictional.sqlite").path])
                    .write(to: data.appendingPathComponent("connection-scopes-runtime.json"), options: .atomic)
            }
            func texts() async -> [String] { await Task.detached { inspect() }.value }
            func expect(_ what: String, _ wanted: [String] = [], absent: [String] = []) async throws {
                var seen: [String] = []
                for _ in 0..<12 {
                    try await settle()
                    seen = await texts()
                    if wanted.allSatisfy({ w in seen.contains { $0.contains(w) } }) &&
                        absent.allSatisfy({ a in !seen.contains { $0.contains(a) } }) { print("AX ok", what); return }
                }
                preconditionFailure("\(what): wanted \(wanted) without \(absent), saw \(seen)")
            }
            func saved() -> Bool { ConnectionScopes.load(in: support).notifications }
            let connectButton = "AXButton:Connect Notifications"
            let settingsLink = "Open Notifications in System Settings"
            func press() async throws {
                precondition(Self.press("Connect Notifications", in: view), "Connect press failed")
                try await settle()
            }
            // Real input through the window's event path, not the accessibility action.
            func send(_ event: NSEvent?) { if let event { window.sendEvent(event) } }
            func click() async throws {
                guard let node = Self.find("Connect Notifications", in: view),
                      let frame = node.value(forKey: "accessibilityFrame") as? NSRect else { preconditionFailure("No Connect button to click") }
                let point = window.convertPoint(fromScreen: NSPoint(x: frame.midX, y: frame.midY))
                // mouseDown tracks until mouseUp. Sending mouseUp afterwards never returns, so queue it first.
                let up = NSEvent.mouseEvent(with: .leftMouseUp, location: point, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                            windowNumber: window.windowNumber, context: nil, eventNumber: 0, clickCount: 1, pressure: 1)
                if let up { NSApp.postEvent(up, atStart: false) }
                send(NSEvent.mouseEvent(with: .leftMouseDown, location: point, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                        windowNumber: window.windowNumber, context: nil, eventNumber: 0, clickCount: 1, pressure: 1))
                try await settle()
            }
            func key(_ characters: String, code: UInt16) {
                for down in [true, false] {
                    send(NSEvent.keyEvent(with: down ? .keyDown : .keyUp, location: .zero, modifierFlags: [],
                                          timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                                          context: nil, characters: characters, charactersIgnoringModifiers: characters,
                                          isARepeat: false, keyCode: code))
                }
            }
            // Reach the rendered Connect button the way a keyboard-only user does: Tab through the key loop, then press Space.
            // The test launches this binary with keyboard navigation on for this process only, so the native button is a tab stop.
            func keyboard() async throws {
                window.makeKeyAndOrderFront(nil)
                precondition(Self.find("Connect Notifications", in: view) != nil, "No Connect button for keyboard")
                _ = window.makeFirstResponder(nil)
                try await settle()
                let focusedBefore = Self.find("Connect Notifications", in: view)?.value(forKey: "accessibilityFocused") as? Bool
                precondition(focusedBefore != true, "Connect Notifications was focused before any Tab")
                // Count before the first Tab: keyboard navigation alone must never request permission.
                let requestsBeforeTab = requests.count
                var tabs = 0
                while tabs < 12 {
                    let nodeNow = Self.find("Connect Notifications", in: view)
                    if nodeNow?.value(forKey: "accessibilityFocused") as? Bool == true { break }
                    key("\t", code: 48)
                    tabs += 1
                }
                precondition(tabs > 0 && Self.find("Connect Notifications", in: view)?.value(forKey: "accessibilityFocused") as? Bool == true, "Tab never reached Connect Notifications in " + String(tabs) + " presses")
                try await settle()
                // Tab only moves focus. The permission request must come from Space.
                precondition(requests.count == requestsBeforeTab, "Tab navigation requested notification permission")
                let requestsBeforeSpace = requests.count
                precondition(Self.find("Connect Notifications", in: view)?.value(forKey: "accessibilityFocused") as? Bool == true,
                             "Connect Notifications lost focus before Space")
                precondition(requests.count == requestsBeforeSpace, "Tab requested notification permission before Space")
                key(" ", code: 49)
                try await settle()
                precondition(requests.count == requestsBeforeSpace + 1, "Space did not request notification permission exactly once")
            }

            // The flag lives in this binary's defaults domain; never leave it set.
            UserDefaults.standard.removeObject(forKey: MacWorkspace.connectNotificationsFlag)
            defer { UserDefaults.standard.removeObject(forKey: MacWorkspace.connectNotificationsFlag) }
            // Later launches reuse this support folder. Only the synthetic permission is seeded before opening Connections.
            if phase != "first" {
                precondition(saved(), "Saved preference must survive the relaunch")
                UserDefaults.standard.set(true, forKey: MacWorkspace.connectNotificationsFlag)
                try writeMarker(String(getpid()))
                simulated[.notifications] = phase == "restart" ? .connected : .pending
                try await navigate(connections: true)
                if phase == "restart" {
                    try await expect("restart", ["Notifications=" + on], absent: [connectButton, "Turn Off"])
                } else {
                    // macOS permission revoked: Hearth still offers Connect and a way to clear its saved preference.
                    try await expect("revoked", ["Notifications=" + off, connectButton, "AXButton:Turn Off Notifications"],
                                     absent: ["Notifications=" + on, "(no press)"])
                    precondition(Self.press("Turn Off Notifications", in: view), "Turn Off press failed")
                    try await settle()
                    try await expect("cleared", ["Notifications=" + off, connectButton], absent: ["Turn Off"])
                    precondition(!saved())
                }
                precondition(requests.isEmpty)
                print("HEA-604 \(phase) checks passed")
                return
            }
            // Default off: the old toggle stays, no Connect button, nothing is requested.
            try writeMarker(String(getpid()))
            try await navigate(connections: true)
            try await expect("flag off", ["=Files"], absent: [connectButton, "Notifications="])
            precondition(requests.isEmpty)

            // On: a verified pane offers a native, labelled button. Opening it requests nothing.
            UserDefaults.standard.set(true, forKey: MacWorkspace.connectNotificationsFlag)
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("flag on", ["Notifications=" + off, connectButton], absent: ["(no press)"])
            precondition(requests.isEmpty && !saved())

            // Denial: stays disconnected, explains, links to System Settings, saves nothing.
            granting = .denied
            try await click()
            try await expect("denied", ["Notifications=" + off, denial, "AXLink:" + settingsLink], absent: [cancelled, "(no press)"])
            precondition(requests == [.notifications] && !saved() && opened.isEmpty)
            // Activating the rendered link opens exactly the Notifications pane.
            precondition(Self.press(settingsLink, role: .link, in: view), "Settings link press failed")
            try await settle()
            precondition(opened == [FirstLaunchConnection.notifications.settingsURL], "Link opened \(opened)")
            // Reopening Connections: the passive check still knows macOS denied access, so the link stays. Nothing is requested.
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("denied after reopen", ["Notifications=" + off, "AXLink:" + settingsLink], absent: ["(no press)"])
            precondition(requests == [.notifications] && !saved())

            // Cancellation: stays disconnected with retry guidance and no Settings link.
            simulated[.notifications] = .pending
            granting = .failed
            try await keyboard()
            try await expect("cancelled", ["Notifications=" + off, cancelled], absent: [denial, settingsLink])
            precondition(requests.count == 2 && !saved())

            // Saved access lost between polls: the still-visible button must not ask macOS.
            try writeMarker("0")
            precondition(Self.press("Connect Notifications", in: view), "Stale Connect button was not rendered")
            try await settle()
            precondition(requests.count == 2 && !saved(), "Stale Connect asked macOS after access was lost")
            try writeMarker(String(getpid()))
            try await expect("restored", ["Notifications=" + off, connectButton], absent: ["Hearth’s engine is running and is still checking your saved access choices."])

            // Saved access lost while macOS asks: permission is granted but nothing is saved.
            granting = .connected
            pauseRequest = true
            try await press()
            precondition(resumeRequest != nil)
            try writeMarker("0")
            pauseRequest = false
            resumeRequest?.resume()
            try await expect("lost access", ["Hearth’s engine is running and is still checking your saved access choices.", "AXButton:Retry"],
                             absent: ["Notifications=" + on, "Notifications=" + off])
            // Exact button labels: "AXButton:Connect" is a prefix of the sidebar "AXButton:Connections".
            let lost = await texts()
            precondition(!lost.contains(connectButton) && !lost.contains("AXButton:Connect") &&
                         !lost.contains(connectButton + " (no press)") && !lost.contains("AXButton:Connect (no press)"),
                         "lost access still offers Connect: \(lost)")
            precondition(!saved())

            // Access verified again, permission still pending: Connect grants it, saves, and the first render shows Connected.
            try writeMarker(String(getpid()))
            simulated[.notifications] = .pending
            try await expect("recovered", ["Notifications=" + off, connectButton])
            let before = requests.count
            try await press()
            let after = await texts()
            precondition(requests.count == before + 1, "Connect did not request the first-time grant")
            precondition(after.contains("Notifications=" + on) && !after.contains(connectButton) && saved(),
                         "First render after grant was not Connected: \(after)")

            // A disconnect made in a reopened pane while the permission prompt is open survives the grant,
            // and that reopened pane shows Connected once the request finishes.
            precondition(Self.press("Disconnect Notifications", in: view), "Disconnect Notifications press failed")
            try await settle()
            try await expect("disconnected again", ["Notifications=" + off, connectButton])
            precondition(!saved())
            let folder = root.appendingPathComponent("hea604-folder", isDirectory: true)
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            var seeded = ConnectionScopes.load(in: support)
            seeded.folders = [ConnectionScopes.Folder(folder)!]
            try seeded.save(in: support)
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("folder selected", ["=Selected folders", "AXButton:Disconnect Files", "Notifications=" + off, connectButton])
            granting = .connected
            pauseRequest = true
            resumeRequest = nil
            try await press()
            precondition(resumeRequest != nil, "Connect did not reach the permission prompt")
            let requestsBeforeGrant = requests.count
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("reopened while pending", ["AXButton:Disconnect Files", "Notifications=" + off])
            precondition(Self.press("Disconnect Files", in: view), "Disconnect Files press failed")
            try await settle()
            try await expect("files disconnected while pending", ["=Files", "=Disconnected"], absent: ["AXButton:Disconnect Files", "=Selected folders"])
            precondition(ConnectionScopes.load(in: support).folders.isEmpty, "Disconnect Files did not save")
            pauseRequest = false
            resumeRequest?.resume()
            resumeRequest = nil
            try await expect("reopened pane after grant", ["Notifications=" + on, "=Disconnected"], absent: [connectButton, "=Selected folders"])
            let granted = ConnectionScopes.load(in: support)
            precondition(granted.notifications && granted.folders.isEmpty,
                         "Grant overwrote the disconnect made while the prompt was open: notifications=\(granted.notifications) folders=\(granted.folders.count)")
            precondition(requests.count == requestsBeforeGrant, "Reopened pane requested permission again")

            // HEA-698: a pane reopened while Connect is pending shows retry guidance after the request is cancelled.
            precondition(Self.press("Disconnect Notifications", in: view), "Disconnect Notifications press failed")
            try await settle()
            simulated[.notifications] = .pending
            try await expect("ready to cancel", ["Notifications=" + off, connectButton])
            granting = .failed
            pauseRequest = true
            resumeRequest = nil
            let requestsBeforeCancel = requests.count
            try await press()
            precondition(resumeRequest != nil, "Connect did not reach the permission prompt")
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("reopened while connect pending", ["Notifications=" + off], absent: [cancelled])
            pauseRequest = false
            resumeRequest?.resume()
            resumeRequest = nil
            try await expect("reopened pane after cancel", ["Notifications=" + off, cancelled, connectButton],
                             absent: [denial, settingsLink, "(no press)"])
            precondition(requests.count == requestsBeforeCancel + 1 && !saved(), "Cancelled Connect saved a grant or repeated the request")

            // HEA-698: an unreadable scopes file shows the save error and stays byte for byte unchanged.
            var seededFolder = ConnectionScopes()
            seededFolder.folders = [ConnectionScopes.Folder(folder)!]
            try seededFolder.save(in: support)
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("folder before bad file", ["AXButton:Disconnect Files"])
            let unreadable = Data("{not json".utf8)
            try unreadable.write(to: ConnectionScopes.file(in: support), options: .atomic)
            precondition(Self.press("Disconnect Files", in: view), "Disconnect Files press failed")
            try await expect("unreadable scopes", ["Hearth couldn’t save the connection change."])
            let afterPress = try Data(contentsOf: ConnectionScopes.file(in: support))
            precondition(afterPress == unreadable, "Unreadable scopes file was overwritten")
            // HEA-698: a file that exists but cannot be read (not a missing file) also shows the error and stays unchanged.
            let scopesFile = ConnectionScopes.file(in: support)
            let readable = try JSONEncoder().encode(seededFolder)
            try readable.write(to: scopesFile, options: .atomic)
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("folder before locked file", ["AXButton:Disconnect Files"], absent: ["Hearth couldn’t save the connection change."])
            try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: scopesFile.path)
            precondition(Self.press("Disconnect Files", in: view), "Disconnect Files press failed")
            try await expect("locked scopes", ["Hearth couldn’t save the connection change."])
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: scopesFile.path)
            let afterLocked = try Data(contentsOf: scopesFile)
            precondition(afterLocked == readable, "Locked scopes file was overwritten")
            // HEA-698 with the flag off: scope saves still apply to what is on disk and never overwrite unreadable data.
            UserDefaults.standard.removeObject(forKey: MacWorkspace.connectNotificationsFlag)
            try readable.write(to: scopesFile, options: .atomic)
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("flag off folder", ["AXButton:Disconnect Files"], absent: [connectButton])
            var newer = seededFolder
            newer.notifications = true
            try newer.save(in: support)
            precondition(Self.press("Disconnect Files", in: view), "Disconnect Files press failed")
            try await settle()
            let merged = try JSONDecoder().decode(ConnectionScopes.self, from: Data(contentsOf: scopesFile))
            precondition(merged.notifications && merged.folders.isEmpty, "Flag-off save used stale choices instead of the newer file")
            try seededFolder.save(in: support)
            try await navigate(connections: false)
            try await navigate(connections: true)
            try await expect("flag off folder again", ["AXButton:Disconnect Files"], absent: ["Hearth couldn’t save the connection change."])
            try unreadable.write(to: scopesFile, options: .atomic)
            precondition(Self.press("Disconnect Files", in: view), "Disconnect Files press failed")
            try await expect("flag off unreadable", ["Hearth couldn’t save the connection change."])
            let afterFlagOff = try Data(contentsOf: scopesFile)
            precondition(afterFlagOff == unreadable, "Flag-off save overwrote malformed scopes")
            // Relaunch phases start from a saved grant.
            var granted2 = ConnectionScopes()
            granted2.notifications = true
            try granted2.save(in: support)

            // Fresh launches (restart, revoked) are run by the test against this same support folder.
            print("HEA-604 flag, denial, cancellation, lost access and success checks passed")
            return
        }
        if let fallback = fixture.fallback {
            simulated = [.calendar: .denied, .email: .connected, .files: .failed]
            try await navigate(connections: true)
            await check(fallback)
            precondition(reads == FirstLaunchConnection.allCases)
            let text = await Task.detached { inspect() }.value.joined(separator: " ")
            precondition(text.contains("Hearth’s engine isn’t running.") && text.contains("AXButton:Retry"))
            precondition(!text.contains("macOS grants full Calendar access") && !text.contains("=Connected"))

            // Exercise the real marker check in a disposable HOME. Never take either
            // catalog branch while management is active.
            simulated = [.calendar: .denied, .email: .denied]
            try await navigate(connections: false)
            let data = HearthPaths.shared.dataDirectory.resolvingSymlinksInPath()
            precondition(data.path.hasPrefix(root.resolvingSymlinksInPath().path + "/"))
            try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
            let marker = data.appendingPathComponent("connection-scopes-runtime.json")
            let defaults = UserDefaults(suiteName: "hea567-\(UUID())")!
            defaults.register(defaults: [HearthNbCutoverStore.userDefaultsKey: true,
                                         HearthEngineStore.userDefaultsKey: "nb"])
            DaemonManager.preferences = defaults
            let fake = FakeLaunchctlRunner()
            fake.responses["gui/\(getuid())/com.hearth.nb"] = "pid = \(getpid())"
            DaemonManager.launchctlRunner = fake
            func writeMarker(_ pid: String) throws {
                try JSONEncoder().encode([pid, data.appendingPathComponent("fictional.sqlite").path])
                    .write(to: marker, options: .atomic)
            }
            func expectControls(_ visible: Bool) async throws {
                for _ in 0..<12 {
                    try await settle()
                    let pane = await Task.detached { inspect() }.value.joined(separator: " ")
                    if pane.contains("macOS grants full Calendar access") == visible &&
                        pane.contains("Hearth’s engine is running and is still checking your saved access choices.") != visible { return }
                }
                let texts = await Task.detached { inspect() }.value
                preconditionFailure("Expected managed controls \(visible), saw \(texts)")
            }
            try writeMarker("0")
            try await navigate(connections: true)
            try await expectControls(false)
            await check(["Access denied", "Access denied", "Unconfirmed", "Unconfirmed"])
            try writeMarker(String(getpid()))
            let verified = await DaemonManager.shared.connectionScopeDatabase()
            precondition(verified == data.appendingPathComponent("fictional.sqlite").path, "Expected verified fake marker")
            try await expectControls(true)
            try writeMarker("0")
            try await expectControls(false)
            await check(["Access denied", "Access denied", "Unconfirmed", "Unconfirmed"])
            print("HEA-567 unavailable, stale, verified and lost marker checks passed")
            return
        }
        let pending = Array(repeating: "Unconfirmed", count: 4)
        for _ in 0..<2 {
            try await navigate(connections: true)
            await check(pending)
            precondition(reads == FirstLaunchConnection.allCases)
            try await navigate(connections: false)
            await check([])
            precondition(reads.isEmpty)
        }
        simulated = [.calendar: .connected, .email: .denied, .notifications: .failed]
        pauseEmail = true
        try await navigate(connections: true)
        precondition(resumeEmail != nil)
        await check(["Mac permission granted", "Checking…", "Checking…", "Checking…"])
        pauseEmail = false
        resumeEmail?.resume()
        try await settle()
        guard let mixed = fixture.mixed else { preconditionFailure("Missing expected AX rows") }
        await check(mixed)
        precondition(reads == FirstLaunchConnection.allCases)

        try await navigate(connections: false)
        simulated[.email] = .connected
        try await navigate(connections: true)
        await check(["Mac permission granted", "Mail automation allowed", "Unconfirmed", "Check failed"])
        precondition(reads == FirstLaunchConnection.allCases)

        try await navigate(connections: false)
        simulated[.files] = .connected
        simulated[.notifications] = .connected
        try await navigate(connections: true)
        await check(["Mac permission granted", "Mail automation allowed", "Setup folder readable", "Mac permission granted"])
        precondition(reads == FirstLaunchConnection.allCases)
    }
}
