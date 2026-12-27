import AppKit
import SwiftUI

@main @MainActor
struct SidebarWorkingChecks {
    struct Fixture: Decodable {
        let title: String
        let reply: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Sidebar activity check failed: \(error)") }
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

    static func verify() async throws {
        let args = CommandLine.arguments
        let root = URL(fileURLWithPath: args[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            let directory = support.appendingPathComponent("workspace-chats")
            for _ in 0..<2 {
                try FirstLocalChatHistory.write([.init(role: "user", content: fixture.title),
                                                 .init(role: "assistant", content: fixture.reply)],
                                                to: directory.appendingPathComponent(UUID().uuidString))
            }
            var replies: [String: CheckedContinuation<FirstLocalChatMessage, Error>] = [:]
            var check: CheckedContinuation<String, Error>?
            var calls: [String] = []
            let runtime = MacChecks.Runtime(enabled: { false }, running: { fatalError("Service") }, run: { request in
                precondition(request["action"] == "decline")
                calls.append("decline")
                return try await withCheckedThrowingContinuation { check = $0 }
            }, notify: { _, _ in fatalError("Notification") })
            let store = WorkspaceChats(support: support, reply: { messages in
                let key = messages.last!.content
                calls.append(key)
                return try await withCheckedThrowingContinuation { replies[key] = $0 }
            }, guardRoot: URL(fileURLWithPath: args[2]), python: URL(fileURLWithPath: args[3]), runtime: runtime)
            store.load()
            let a = store.chats[0].id, b = store.chats[1].id, c = store.create()!
            store.setDraft("Draft A", in: a)
            store.setDraft("Draft B", in: b)
            store.setDraft("Idle draft", in: c)
            let panel = NSPanel(contentRect: NSRect(origin: NSPoint(x: -30000, y: -30000), size: size),
                                styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.alphaValue = 0
            panel.ignoresMouseEvents = true
            defer { panel.orderOut(nil) }
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            panel.contentView = view
            panel.setContentSize(size)
            panel.orderBack(nil)
            func select(_ id: URL) async throws {
                store.open(chat: id.lastPathComponent, update: "latest")
                try await Task.sleep(for: .milliseconds(350))
                precondition(store.target == nil)
            }
            func sidebar(_ busy: [URL], drafts: [URL]) async throws -> Data {
                try await Task.sleep(for: .milliseconds(350))
                view.layoutSubtreeIfNeeded()
                precondition(view.bounds.size == size && store.chats.filter(\.sending).map(\.id) == busy)
                let labels = await Task.detached { inspect() }.value
                let rows = labels.filter { $0.hasPrefix("button:" + fixture.title) || $0.hasPrefix("button:Untitled Chat") }
                func suffix(_ id: URL) -> String {
                    if busy.contains(id) { return ", Working" }
                    return drafts.contains(id) ? ", Draft" : ""
                }
                let expected = ["button:Untitled Chat" + suffix(c),
                                "button:\(fixture.title), 2 of 2" + suffix(b),
                                "button:\(fixture.title), 1 of 2" + suffix(a)]
                precondition(rows == expected, "Busy count \(busy.count), expected \(expected), got \(rows)")
                precondition(labels.contains("text:Untitled Chat") && store.chats[2].draft == "Idle draft")
                let image = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
                view.cacheDisplay(in: view.bounds, to: image)
                let scale = CGFloat(image.pixelsWide) / size.width
                let rail = image.cgImage!.cropping(to: CGRect(x: 0, y: 0, width: 206 * scale, height: CGFloat(image.pixelsHigh)))!
                return NSBitmapImageRep(cgImage: rail).representation(using: .png, properties: [:])!
            }
            try await select(c)
            let idle = try await sidebar([], drafts: [a, b, c])
            try await select(a)
            let first = Task { await store.send(in: a) }
            try await select(b)
            let second = Task { await store.send(in: b) }
            try await select(c)
            let both = try await sidebar([a, b], drafts: [c])
            replies["Draft A"]!.resume(returning: .init(role: "assistant", content: "Packed"))
            _ = await first.value
            let justB = try await sidebar([b], drafts: [c])
            precondition(store.chats[0].draft.isEmpty && store.chats[0].messages.last?.content == "Packed")
            replies["Draft B"]!.resume(throwing: CancellationError())
            _ = await second.value
            let cleared = try await sidebar([], drafts: [b, c])
            precondition(store.chats[1].draft == "Draft B" && store.chats[1].sendIssue == .unfinished)
            let card = Task { await store.act(.decline, in: a) }
            let justA = try await sidebar([a], drafts: [b, c])
            check!.resume(throwing: CancellationError())
            await card.value
            let done = try await sidebar([], drafts: [b, c])
            precondition(store.chats[0].error != nil && calls == ["Draft A", "Draft B", "decline"])
            precondition(cleared == done && idle != cleared)
            precondition(Set([idle, both, justB, cleared, justA]).count == 5)
            print("Verified independent rows at \(size)")
        }
    }
}
