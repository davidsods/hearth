import AppKit
import SwiftUI

final class DraftTestApplication: NSApplication {
    weak var workspace: NSWindow?
    override var keyWindow: NSWindow? { workspace }
    override var mainWindow: NSWindow? { workspace }
}

@main @MainActor
struct SidebarDraftChecks {
    struct Fixture: Decodable {
        let title: String
        let reply: String
    }

    static func main() {
        let app = DraftTestApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Sidebar draft check failed: \(error)") }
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
        var verified = 0
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            let directory = support.appendingPathComponent("workspace-chats")
            for _ in 0..<2 {
                try FirstLocalChatHistory.write([.init(role: "user", content: fixture.title),
                                                 .init(role: "assistant", content: fixture.reply)],
                                                to: directory.appendingPathComponent(UUID().uuidString))
            }
            var replies: [String: CheckedContinuation<FirstLocalChatMessage, Error>] = [:]
            try Data("{".utf8).write(to: FirstLocalChatHistory.file(in: support))
            var calls = 0
            let runtime = MacChecks.Runtime(enabled: { false }, running: { fatalError("Service") },
                run: { _ in fatalError("Check") }, notify: { _, _ in fatalError("Notification") })
            let store = WorkspaceChats(support: support, reply: { messages in
                let key = messages.last!.content
                calls += 1
                return try await withCheckedThrowingContinuation { replies[key] = $0 }
            }, guardRoot: URL(fileURLWithPath: args[2]), python: URL(fileURLWithPath: args[3]), runtime: runtime)
            store.load()
            precondition(!store.chats[0].readable)
            let a = store.chats[1].id, b = store.chats[2].id, c = store.create()!
            store.setDraft("   \n", in: store.create()!)
            let panel = NSPanel(contentRect: NSRect(origin: NSPoint(x: -30000, y: -30000), size: size),
                                styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.alphaValue = 0
            panel.ignoresMouseEvents = true
            defer { panel.orderOut(nil) }
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            panel.contentView = view
            panel.setContentSize(size)
            (NSApp as! DraftTestApplication).workspace = panel
            panel.orderBack(nil)
            func select(_ id: URL) async throws {
                store.open(chat: id.lastPathComponent, update: "latest")
                try await Task.sleep(for: .milliseconds(350))
                precondition(store.target == nil)
            }
            func type(_ text: String, in id: URL) async throws {
                try await select(id)
                func field(_ node: NSView) -> NSTextField? {
                    if let f = node as? NSTextField, f.isEditable { return f }
                    return node.subviews.compactMap(field).first
                }
                precondition(panel.makeFirstResponder(field(view)!))
                for char in text {
                    panel.sendEvent(NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [],
                        timestamp: 0, windowNumber: panel.windowNumber, context: nil, characters: String(char),
                        charactersIgnoringModifiers: String(char), isARepeat: false, keyCode: 0)!)
                }
                try await Task.sleep(for: .milliseconds(300))
                precondition(store.chats.first { $0.id == id }?.draft == text)
            }
            func sidebar(_ first: String, _ second: String) async throws -> (Data, Bool) {
                try await Task.sleep(for: .milliseconds(350))
                view.layoutSubtreeIfNeeded()
                precondition(view.bounds.size == size)
                let labels = await Task.detached { inspect() }.value
                let rows = labels.filter { $0.hasPrefix("button:" + fixture.title) ||
                    $0.hasPrefix("button:Untitled Chat") || $0.hasPrefix("button:Unavailable Chat") }
                let expected = ["button:Untitled Chat, 2 of 2", "button:Untitled Chat, 1 of 2",
                                "button:\(fixture.title), 2 of 2" + second,
                                "button:\(fixture.title), 1 of 2" + first, "button:Unavailable Chat"]
                precondition(labels.contains("text:Untitled Chat") && store.chats[3].draft.isEmpty)
                precondition(!labels.contains { $0.contains("violet") || $0.contains("orange") })
                let image = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
                view.cacheDisplay(in: view.bounds, to: image)
                let scale = CGFloat(image.pixelsWide) / size.width
                let rail = image.cgImage!.cropping(to: CGRect(x: 0, y: 0, width: 206 * scale, height: CGFloat(image.pixelsHigh)))!
                return (NSBitmapImageRep(cgImage: rail).representation(using: .png, properties: [:])!, rows == expected)
            }
            try await select(c)
            let idle = try await sidebar("", "")
            precondition(idle.1, "Initial rows")
            try await type("violet", in: a)
            try await select(c)
            let one = try await sidebar(", Draft", "")
            try await type("orange", in: b)
            try await select(c)
            let two = try await sidebar(", Draft", ", Draft")
            let visible = Set([idle.0, one.0, two.0]).count
            print("Width \(size.width) distinct sidebar renders \(visible)/3, draft AX \(one.1 && two.1)")
            fflush(stdout)
            precondition(calls == 0)
            guard visible == 3 && one.1 && two.1 else { continue }
            let first = Task { await store.send(in: a) }
            let second = Task { await store.send(in: b) }
            let pending = try await sidebar(", Working", ", Working")
            precondition(pending.1 && pending.0 != two.0)
            replies["violet"]!.resume(returning: .init(role: "assistant", content: fixture.reply))
            await first.value
            let success = try await sidebar("", ", Working")
            precondition(success.1 && store.chats[1].draft.isEmpty && store.chats[1].messages.count == 4)
            replies["orange"]!.resume(throwing: URLError(.timedOut))
            await second.value
            let failure = try await sidebar("", ", Draft")
            precondition(failure.1 && store.chats[2].draft == "orange" && store.chats[2].sendIssue != nil)
            precondition(Set([idle.0, one.0, two.0, pending.0, success.0, failure.0]).count == 6 && calls == 2)
            verified += 1
        }
        precondition(verified == 2, "Expected two visibly and accessibly marked drafts at both widths")
    }
}
