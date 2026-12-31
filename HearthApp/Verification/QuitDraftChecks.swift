import AppKit
import SwiftUI

// Substitute only shared services. Exercise the shipping delegate through AppKit.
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

@main @MainActor enum QuitDraftChecks {
    struct Fixture: Decodable { let prompt, unsent, inFlight, reply: String }

    static func main() {
        UserDefaults.standard.register(defaults: [OnboardingStore.completedKey: true, MacWorkspace.flag: false,
                                                  WorkspaceChats.stopReplyFlag: false, AppLock.flag: false])
        let app = NSApplication.shared
        let delegate = HearthAppDelegate()
        app.delegate = delegate
        Task {
            do { try await verify(delegate) }
            catch {
                FileHandle.standardError.write(Data("Fixture failed: \(error)\n".utf8))
                exit(EXIT_FAILURE)
            }
        }
        app.run()
    }

    static func verify(_ delegate: HearthAppDelegate) async throws {
        let args = CommandLine.arguments
        let root = URL(fileURLWithPath: args[1], isDirectory: true)
        let mode = args[2]
        UserDefaults.standard.register(defaults: ["hearth.macChatPendingMessage.enabled": mode == "cancel"])
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        while !HearthServices.launched { await Task.yield() }
        // Enable the workspace quit path after startup so the isolated app starts no watcher.
        UserDefaults.standard.register(defaults: [MacWorkspace.flag: true])
        let cancelled = DispatchSemaphore(value: 0)
        var release: CheckedContinuation<Void, Never>?
        let store = WorkspaceChats(support: root, reply: { messages in
            precondition(messages.last?.content == fixture.inFlight)
            return await withTaskCancellationHandler {
                await withCheckedContinuation { release = $0 }
                return .init(role: "assistant", content: fixture.reply)
            } onCancel: {
                cancelled.signal()
            }
        }, guardRoot: URL(fileURLWithPath: args[3]), python: URL(fileURLWithPath: args[4]),
           runtime: .init(enabled: { false }))
        HearthServices.chats = store
        store.load()

        if mode == "reopen" {
            precondition(store.chats.count == 2)
            let saved = store.chats.first { !$0.messages.isEmpty }!
            precondition(saved.messages.map(\.content) == [fixture.prompt, fixture.reply])
            precondition(saved.draft == fixture.unsent, "The saved chat lost its draft")
            precondition(store.chats.first { $0.messages.isEmpty }?.draft == fixture.inFlight,
                         "The draft-only chat lost its input or gained an unfinished turn")
            NSApp.terminate(nil)
            return
        }

        if mode == "modal" {
            let alert = NSAlert()
            alert.messageText = "Synthetic confirmation"
            alert.addButton(withTitle: "Accept")
            alert.addButton(withTitle: "Cancel")
            let observer = NotificationCenter.default.addObserver(forName: NSApplication.willTerminateNotification,
                object: nil, queue: .main) { _ in
                MainActor.assumeIsolated {
                    precondition(!alert.window.isVisible, "Quit left the dialog visible")
                }
            }
            defer { NotificationCenter.default.removeObserver(observer) }
            RunLoop.main.perform(inModes: [.modalPanel]) {
                MainActor.assumeIsolated {
                    precondition(NSApp.modalWindow === alert.window)
                    Self.menuQuit()
                }
            }
            precondition(alert.runModal() != .alertFirstButtonReturn, "Quit accepted the dialog")
            return
        }

        let saved = store.create()!
        try FirstLocalChatHistory.write([.init(role: "user", content: fixture.prompt),
                                         .init(role: "assistant", content: fixture.reply)], to: saved)
        let draftOnly = store.create()!
        store.setDraft(fixture.unsent, in: saved)
        store.setDraft(fixture.inFlight, in: draftOnly)

        if mode == "cancel" {
            let send = Task { await store.send(in: draftOnly) }
            while release == nil { await Task.yield() }
            precondition(store.chats.last?.pendingMessage == fixture.inFlight && store.chats.last?.pendingText == nil)
            precondition(store.chats.last?.draft.isEmpty == true)
            // Exercise AppKit's termination decision while letting a late provider result run.
            precondition(delegate.applicationShouldTerminate(NSApp) == .terminateNow)
            precondition(cancelled.wait(timeout: .now()) == .success, "Quit did not cancel the reply")
            release!.resume()
            _ = await send.value
            let history = try FirstLocalChatHistory.read(from: draftOnly)
            precondition(history.isEmpty && store.chats.last?.messages.isEmpty == true)
            NSApp.terminate(nil)
            return
        }

        let window = NSWindow(contentRect: NSRect(x: 50, y: 50, width: 920, height: 640),
                              styleMask: [.titled, .closable], backing: .buffered, defer: false)
        window.contentView = NSHostingView(rootView: MacWorkspace(store: store))
        NSApp.setActivationPolicy(.regular)
        NSApp.activate()
        window.makeKeyAndOrderFront(nil)
        let key = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command,
            timestamp: 0, windowNumber: window.windowNumber, context: nil, characters: "f",
            charactersIgnoringModifiers: "f", isARepeat: false, keyCode: 3)!
        let deadline = ContinuousClock.now + .seconds(3)
        while window.attachedSheet == nil && ContinuousClock.now < deadline {
            if window.attachedSheet == nil { _ = window.performKeyEquivalent(with: key) }
            await Task.yield()
        }
        precondition(window.attachedSheet != nil, "Find in Chats did not open")
        _ = NotificationCenter.default.addObserver(forName: NSApplication.willTerminateNotification,
            object: nil, queue: .main) { _ in
            precondition(window.attachedSheet == nil, "Quit left Find in Chats attached")
        }
        print("Find in Chats open")
        fflush(stdout)
        if mode == "search-menu" { Self.menuQuit() }
    }

    static func menuQuit() {
        precondition(NSApp.sendAction(#selector(NSApplication.terminate(_:)), to: NSApp, from: nil))
    }
}
