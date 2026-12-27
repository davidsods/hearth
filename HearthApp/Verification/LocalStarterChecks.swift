import AppKit
import SwiftUI

@main @MainActor
struct LocalStarterChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Empty chat check failed: \(error)") }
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
            if role == "AXStaticText" { texts.append("text:" + (attribute("AXValue") as? String ?? label)) }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                visit(child)
            }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return texts
    }

    nonisolated static func locate(_ label: String) -> (CGPoint, Bool) {
        func find(_ element: AXUIElement) -> AXUIElement? {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            if attribute("AXRole") as? String == "AXButton",
               attribute("AXDescription") as? String == label { return element }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                if let match = find(child) { return match }
            }
            return nil
        }
        guard let button = find(AXUIElementCreateApplication(getpid())) else { fatalError("Missing \(label)") }
        var enabled: CFTypeRef?
        AXUIElementCopyAttributeValue(button, "AXEnabled" as CFString, &enabled)
        guard let active = enabled as? Bool else { fatalError("Missing button state") }
        var position: CFTypeRef?
        var size: CFTypeRef?
        AXUIElementCopyAttributeValue(button, "AXPosition" as CFString, &position)
        AXUIElementCopyAttributeValue(button, "AXSize" as CFString, &size)
        var origin = CGPoint.zero, bounds = CGSize.zero
        precondition(AXValueGetValue(position as! AXValue, .cgPoint, &origin))
        precondition(AXValueGetValue(size as! AXValue, .cgSize, &bounds))
        return (CGPoint(x: origin.x + bounds.width / 2, y: origin.y + bounds.height / 2), active)
    }


    static func verify() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        for (checks, calendar) in [(true, FirstLaunchOutcome.denied), (true, .pending),
                                   (true, .connected), (false, .pending)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            let ready = calendar == .connected
            if ready {
                try ConnectionScopes(calendar: .init(id: "fictional", label: "Test calendar")).save(in: support)
            }
            var calls = [String]()
            var replies = 0
            var reads = 0
            let runtime = MacChecks.Runtime(enabled: { checks }, running: { true }, run: { payload in
                guard payload["action"] == "say", let text = payload["text"], let chat = payload["chat"]
                else { fatalError("Unexpected check action") }
                calls.append(text)
                if text == fixture.prompt { return "" }
                precondition(ready && text == FirstLaunch.suggestion)
                let card: [String: Any] = ["chat": chat, "state": "proposed", "summary": "Test calendar",
                                           "note": "", "next": "", "can_resume": false]
                try JSONSerialization.data(withJSONObject: ["checks": [card], "updates": []])
                    .write(to: support.appendingPathComponent("data/mac-checks.json"))
                return "Review this check."
            }, notify: { _, _ in fatalError("Unexpected notification") })
            let store = WorkspaceChats(support: support, reply: { messages in
                precondition(messages.last?.content == fixture.prompt)
                replies += 1
                return .init(role: "assistant", content: fixture.reply)
            }, guardRoot: URL(fileURLWithPath: CommandLine.arguments[2]),
               python: URL(fileURLWithPath: CommandLine.arguments[3]), runtime: runtime)
            let id = store.create()!
            let view = NSHostingView(rootView: MacWorkspace(store: store) { source, request in
                precondition(source == .calendar && !request)
                reads += 1
                return calendar
            })
            let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 660, height: 420),
                                styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            panel.alphaValue = 0
            panel.contentView = view
            panel.orderBack(nil)
            defer { panel.orderOut(nil); panel.contentView = nil }
            func settle() async throws {
                try await Task.sleep(for: .milliseconds(400))
                view.layoutSubtreeIfNeeded()
            }
            func tryButton(_ label: String) async -> Bool {
                let (center, enabled) = await Task.detached { locate(label) }.value
                let point = panel.convertPoint(fromScreen: CGPoint(x: center.x, y: NSScreen.screens[0].frame.maxY - center.y))
                func find(in node: NSView) -> NSButton? {
                    if let button = node as? NSButton, button.convert(button.bounds, to: nil).contains(point) { return button }
                    for child in node.subviews {
                        if let match = find(in: child) { return match }
                    }
                    return nil
                }
                guard let button = find(in: view) else { fatalError("Missing native button for \(label)") }
                precondition(button.isEnabled == enabled)
                button.performClick(nil)
                return enabled
            }

            try await settle()
            let initial = await Task.detached { inspect() }.value
            precondition(initial.contains("button:" + fixture.prompt) == checks)
            precondition(initial.contains("button:" + FirstLaunch.suggestion) == checks)
            precondition(initial.contains("text:Try asking “\(fixture.prompt)”") == !checks)
            let guidance = "text:Meeting checks need Calendar access and a calendar selected in Connections. Review the check before turning it on."
            precondition(initial.contains(guidance) == checks)
            precondition(reads == 0 && calls.isEmpty && replies == 0 && store.chats.last?.draft == "")
            guard checks else { print("Checks off guidance preserved"); continue }

            let draft = "Keep this draft"
            store.setDraft(draft, in: id)
            try await settle()
            for title in [fixture.prompt, FirstLaunch.suggestion] {
                let enabled = await tryButton(title)
                precondition(!enabled && store.chats.last?.draft == draft)
            }
            store.setDraft("", in: id)
            try await settle()
            let prompt = ready ? FirstLaunch.suggestion : fixture.prompt
            let enabled = await tryButton(prompt)
            try await settle()
            precondition(enabled && store.chats.last?.draft == prompt && store.chats.last?.messages.isEmpty == true)
            precondition(calls.isEmpty && replies == 0 && store.check(in: id) == nil)
            let sent = await tryButton("Send")
            precondition(sent)
            for _ in 0..<12 {
                try await settle()
                if store.chats.last?.messages.count == 2 { break }
            }
            precondition(reads == 0 && calls == [prompt])
            precondition(store.chats.last?.messages.map(\.content) == [prompt, ready ? "Review this check." : fixture.reply])
            let result = await Task.detached { inspect() }.value
            precondition(result.contains("button:Turn On") == ready)
            precondition(store.check(in: id)?.state == (ready ? .proposed : nil))
            precondition(replies == (ready ? 0 : 1))
            print("Calendar fixture", calendar, "explicit send verified")
        }
    }
}
