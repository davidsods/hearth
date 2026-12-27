import AppKit
import SwiftUI

@main @MainActor
struct ChatCreationChecks {
    struct Fixture: Decodable {
        let title: String
        let reply: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("New Chat recovery check failed: \(error)") }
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
            if role == "AXButton" { texts.append("button:" + label) }
            if role == "AXStaticText" || role == "AXHeading" { texts.append("text:" + (attribute("AXValue") as? String ?? label)) }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                visit(child)
            }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return texts
    }

    static func field(in view: NSView) -> NSTextField? {
        if let control = view as? NSTextField, control.isEditable { return control }
        for child in view.subviews {
            if let control = field(in: child) { return control }
        }
        return nil
    }

    static func newButton(in view: NSView) -> NSButton? {
        if let button = view as? NSButton, button.keyEquivalent == "n" { return button }
        for child in view.subviews {
            if let button = newButton(in: child) { return button }
        }
        return nil
    }

    static func verify() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let fm = FileManager.default
        let creation = "Hearth couldn’t create a chat."
        let listing = "Hearth couldn’t open the chat list."
        var failures: [String] = []
        for failedLoad in [false, true] {
            let support = root.appendingPathComponent(UUID().uuidString)
            let directory = support.appendingPathComponent("workspace-chats")
            let parked = support.appendingPathComponent("parked")
            try FirstLocalChatHistory.write([.init(role: "user", content: fixture.title),
                                             .init(role: "assistant", content: fixture.reply)], to: support)
            if failedLoad {
                try Data("obstruction".utf8).write(to: directory)
            } else {
                let damaged = directory.appendingPathComponent(UUID().uuidString)
                try fm.createDirectory(at: damaged, withIntermediateDirectories: true)
                try Data("{".utf8).write(to: FirstLocalChatHistory.file(in: damaged))
            }
            var calls = 0
            let store = WorkspaceChats(support: support, reply: { _ in
                calls += 1
                throw CancellationError()
            }, guardRoot: nil, python: root, runtime: .init(enabled: { false }))
            store.load()
            precondition(store.error == (failedLoad ? listing : nil))
            let original = store.chats.map(\.id)
            precondition(original.count == (failedLoad ? 1 : 2))
            store.setDraft("Keep my draft", in: support)
            // Seed an unrelated failed turn before exercising the real New Chat button.
            _ = await store.send(in: support)
            precondition(calls == 1 && store.chats[0].sendIssue == .unfinished)
            if !failedLoad {
                try fm.moveItem(at: directory, to: parked)
                try Data("obstruction".utf8).write(to: directory)
            }
            let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 920, height: 640),
                                styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.alphaValue = 0
            panel.ignoresMouseEvents = true
            defer { panel.orderOut(nil) }
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            panel.contentView = view
            panel.orderBack(nil)
            func labels() async throws -> [String] {
                try await Task.sleep(for: .milliseconds(400))
                view.layoutSubtreeIfNeeded()
                return await Task.detached { inspect() }.value
            }
            store.open(chat: "first", update: "latest")
            let initial = try await labels()
            precondition(initial.contains("text:" + fixture.title) && initial.contains("text:" + listing) == failedLoad)
            for _ in 0..<2 {
                newButton(in: view)!.performClick(nil)
                let failed = try await labels()
                precondition(failed.contains(where: { $0.contains(creation) }))
                precondition(failed.contains("text:" + fixture.title) && store.chats.map(\.id) == original)
                precondition(field(in: view)?.stringValue == "Keep my draft")
            }
            try fm.moveItem(at: directory, to: support.appendingPathComponent("removed-obstruction"))
            if !failedLoad { try fm.moveItem(at: parked, to: directory) }
            newButton(in: view)!.performClick(nil)
            let recovered = try await labels()
            precondition(store.chats.count == original.count + 1 && store.chats.dropLast().map(\.id) == original)
            precondition(recovered.contains("button:Untitled Chat") && recovered.contains("text:Untitled Chat"))
            precondition(field(in: view)?.stringValue == "" && store.chats.last!.messages.isEmpty)
            if recovered.contains(where: { $0.contains(creation) }) || recovered.contains("text:" + listing) != failedLoad {
                failures.append("loadFailed=\(failedLoad), after retry: \(store.error ?? "none")")
            }
            precondition(store.chats[0].draft == "Keep my draft" && store.chats[0].sendIssue == .unfinished)
            precondition(store.chats[0].messages.map(\.content) == [fixture.title, fixture.reply])
            if !failedLoad {
                precondition(!store.chats[1].readable && store.chats[1].error != nil)
                store.open(chat: original[1].lastPathComponent, update: "latest")
                let unreadable = try await labels()
                precondition(unreadable.contains("text:Hearth couldn’t read this chat."))
            }
            store.open(chat: "first", update: "latest")
            let previous = try await labels()
            precondition(previous.contains("text:" + WorkspaceChats.SendIssue.unfinished.rawValue))
            precondition(field(in: view)?.stringValue == "Keep my draft" && calls == 1)
        }
        precondition(failures.isEmpty, failures.joined(separator: " / "))
        print("Verified repeated failures and retry with and without initial list failure")
    }
}
