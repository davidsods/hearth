import AppKit
import SwiftUI

// Substitute only shared services. Exercise the shipping delegate through SwiftUI and AppKit.
@MainActor enum HearthServices {
    static var launched = false
    static let appState: Void = ()
    static let statusBar = StubBar()
    static var chats: WorkspaceChats!
    @MainActor struct StubBar {
        func install(appState: Void) { launched = true }
        func toggleStatusMenu() { fatalError("Unexpected menu") }
    }
}

@main @MainActor struct QuitDraftChecks: App {
    @NSApplicationDelegateAdaptor(HearthAppDelegate.self) var delegate
    struct Fixture: Decodable {
        let prompt, other, unsent, failed, reply: String
    }

    init() {
        UserDefaults.standard.register(defaults: [OnboardingStore.completedKey: true, MacWorkspace.flag: false])
        _ = NotificationCenter.default.addObserver(forName: NSApplication.willTerminateNotification,
                                                    object: nil, queue: .main) { _ in print("terminated") }
    }

    var body: some Scene {
        Window("Fixture", id: "fixture") { EmptyView() }
            .defaultLaunchBehavior(.suppressed)
            .onChange(of: true, initial: true) { _, _ in
                Task { try await verify() }
            }
    }

    func verify() async throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let mode = CommandLine.arguments[2]
        // Allow the delegate to complete startup with notifications and the checks watcher disabled.
        while !HearthServices.launched { await Task.yield() }
        UserDefaults.standard.register(defaults: [MacWorkspace.flag: true])
        precondition(MacWorkspace.enabled)
        var alerts = 0
        delegate.presentQuitAlert = { alert in
            precondition(["drafts", "unsent", "failed"].contains(mode))
            precondition(alert.buttons.map(\.title) == ["Return to Drafts", "Discard and Quit"])
            precondition(alert.buttons[0].keyEquivalent == "\r" && alert.buttons[1].hasDestructiveAction)
            let text = alert.messageText + alert.informativeText
            precondition(!text.contains(fixture.failed) && !text.contains(fixture.unsent))
            alerts += 1
            if alerts == 1 { return .alertFirstButtonReturn }
            precondition(alerts == 2)
            print("discard")
            return .alertSecondButtonReturn
        }
        var attempts = 0
        let store = WorkspaceChats(support: root, reply: { messages in
            precondition(messages.last?.content == fixture.failed)
            attempts += 1
            throw URLError(.timedOut)
        }, guardRoot: nil, python: root, runtime: .init(enabled: { false }))
        HearthServices.chats = store
        store.load()
        if mode == "seed" {
            for (prompt, answer) in [(fixture.prompt, fixture.reply), (fixture.other, "Use a polar chart.")] {
                try FirstLocalChatHistory.write([.init(role: "user", content: prompt), .init(role: "assistant", content: answer)],
                                                to: store.create()!)
            }
            // Reload the seeded histories exactly as startup does.
            print("seeded")
            NSApp.terminate(nil)
            return
        }
        precondition(store.chats.count == 2)
        let garden = store.chats.first { $0.title == fixture.prompt }!
        let map = store.chats.first { $0.title == fixture.other }!
        precondition(garden.messages.map(\.content) == [fixture.prompt, fixture.reply])
        precondition(map.messages.map(\.content) == [fixture.other, "Use a polar chart."])
        precondition(store.chats.allSatisfy { $0.draft.isEmpty && $0.sendIssue == nil } && attempts == 0)
        if mode == "reopen" {
            print("history intact, drafts empty")
            NSApp.terminate(nil)
            return
        }
        let unsent = mode == "failed" ? "" : fixture.unsent
        let failed = mode == "unsent" ? "" : fixture.failed
        store.setDraft(unsent, in: garden.id)
        if !failed.isEmpty {
            store.setDraft(failed, in: map.id)
            await store.send(in: map.id)
        }
        func checkDrafts() {
            precondition(store.chats.first { $0.id == garden.id }?.draft == unsent)
            precondition(store.chats.first { $0.id == map.id }?.draft == failed)
            precondition(store.chats.first { $0.id == map.id }?.sendIssue == (failed.isEmpty ? nil : .unfinished))
            precondition(attempts == (failed.isEmpty ? 0 : 1))
        }
        checkDrafts()
        let observer = NotificationCenter.default.addObserver(forName: .hearthOpenWorkspace, object: nil,
                                                              queue: .main) { _ in print("workspace") }
        print("drafts ready")
        NSApp.terminate(nil)
        try await Task.sleep(for: .milliseconds(200))
        checkDrafts()
        precondition(alerts == 1)
        NotificationCenter.default.removeObserver(observer)
        print("returned")
        NSApp.terminate(nil)
    }
}
