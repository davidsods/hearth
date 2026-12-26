import AppKit
import SwiftUI

@main
struct SidebarChecks {
    struct Fixture: Decodable {
        let title: String
        let unique: String
        let reply: String
    }

    @MainActor static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Sidebar check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    @MainActor static func verify() async throws {
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let support = root.appendingPathComponent(UUID().uuidString)
        for title in [fixture.title, fixture.unique, fixture.title] {
            let chat = support.appendingPathComponent("workspace-chats/\(UUID())")
            try FirstLocalChatHistory.write([.init(role: "user", content: title),
                                             .init(role: "assistant", content: fixture.reply)], to: chat)
        }
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected request") },
                                   guardRoot: nil, python: root, runtime: .init(enabled: { false }))
        let first = store.create()!
        store.setDraft("Synthetic unsent draft", in: first)
        precondition(MacWorkspace.duplicatePositions(in: store.chats)[first] == nil)
        let second = store.create()!
        let positions = MacWorkspace.duplicatePositions(in: store.chats)
        precondition(positions.count == 4)
        precondition(positions[first]?.marker == "1/2" && positions[second]?.marker == "2/2")
        let labels = store.chats.reversed().map { chat in
            positions[chat.id]?.spokenTitle(chat.title) ?? chat.title
        }
        precondition(labels.prefix(2) == ["Untitled Chat, 2 of 2", "Untitled Chat, 1 of 2"])
        precondition(labels.contains(fixture.unique))
        precondition(labels.contains(fixture.title + ", 1 of 2") && labels.contains(fixture.title + ", 2 of 2"))
        precondition(Set(labels).count == 5)

        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 660, height: 420),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Unexpected permission") })
        window.contentView = view
        func snapshot(_ name: String) async throws -> Data {
            try await Task.sleep(for: .milliseconds(500))
            view.layoutSubtreeIfNeeded()
            precondition(!window.isVisible)
            let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
            view.cacheDisplay(in: view.bounds, to: bitmap)
            let data = bitmap.representation(using: .png, properties: [:])!
            try data.write(to: root.appendingPathComponent(name + ".png"))
            return data
        }
        let latest = try await snapshot("sidebar")
        store.open(chat: first.lastPathComponent, update: "latest")
        let original = try await snapshot("original")
        precondition(store.target == nil && original != latest)
        precondition(store.chats.first { $0.id == first }?.draft == "Synthetic unsent draft")
        precondition(store.chats.first { $0.id == second }?.draft == "")
        precondition(MacWorkspace.duplicatePositions(in: store.chats) == positions)
    }
}
