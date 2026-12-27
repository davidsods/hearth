import AppKit
import SwiftUI

@main @MainActor
struct TranscriptResizeChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let search = CommandLine.arguments.last == "--search"
        let app = search ? SearchTestApplication.shared : NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do {
                if search { try await verifySearch() }
                else { try await verify() }
            } catch { fatalError("Transcript check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    static func descendants<T: NSView>(_ type: T.Type, in view: NSView) -> [T] {
        view.subviews.compactMap { $0 as? T } + view.subviews.flatMap { descendants(type, in: $0) }
    }

    // Ask AX for this process only. Leave the main thread free to service the request.
    nonisolated static func frames(containing marker: String) -> [CGRect] {
        var matches: [CGRect] = []
        func visit(_ element: AXUIElement) {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            let label = attribute("AXDescription") as? String ?? ""
            let value = attribute("AXValue") as? String ?? ""
            if (label.contains(marker) || value.contains(marker)),
               let position = attribute("AXPosition"), let size = attribute("AXSize") {
                var origin = CGPoint.zero, bounds = CGSize.zero
                if AXValueGetValue(position as! AXValue, .cgPoint, &origin),
                   AXValueGetValue(size as! AXValue, .cgSize, &bounds) {
                    matches.append(CGRect(origin: origin, size: bounds))
                }
            }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                visit(child)
            }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return matches
    }

    static func verify() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        let follow = CommandLine.arguments.last == "--follow"
        let wide = NSSize(width: 920, height: 640)
        let narrow = NSSize(width: 660, height: 420)
        var failures: [String] = []
        for place in ["Pine Ridge", "Coral Bay"] {
            let support = root.appendingPathComponent(UUID().uuidString)
            var history: [FirstLocalChatMessage] = []
            for day in 1...24 {
                history.append(.init(role: "user", content: "Plan day \(day) at \(place)."))
                let detail = """
                Day \(day) at \(place). Take the morning shuttle to the visitor center and follow the trail past the old stone bridge.

                Stop for a picnic beside the lookout. Leave enough time to explore the smaller paths and read the signs along the way.

                Return before sunset and meet the evening shuttle at stop \(day).
                """
                history.append(.init(role: "assistant", content: detail))
            }
            try FirstLocalChatHistory.write(history, to: support)
            let store = WorkspaceChats(support: support, reply: { messages in
                precondition(!follow, "Reading an update must never send")
                precondition(messages.last?.content == fixture.prompt)
                return .init(role: "assistant", content: fixture.reply)
            }, guardRoot: URL(fileURLWithPath: CommandLine.arguments[2]),
               python: URL(fileURLWithPath: CommandLine.arguments[3]), runtime: .init(enabled: { false },
                    running: { fatalError("Unexpected daemon") }, run: { _ in fatalError("Unexpected helper") },
                    notify: { _, _ in .appActive }))
            store.load()
            let other = store.create()!
            let draft = "Keep my packing list"
            store.setDraft(draft, in: other)
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: wide.width, height: wide.height),
                                styleMask: [.titled, .nonactivatingPanel, .resizable], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            panel.alphaValue = 0
            panel.contentView = view
            panel.orderBack(nil)
            defer { panel.orderOut(nil); panel.contentView = nil }
            func settle() async throws {
                try await Task.sleep(for: .milliseconds(450))
                view.layoutSubtreeIfNeeded()
            }
            try await settle()
            store.open(chat: "first", update: "latest")
            try await settle()
            guard let scroll = descendants(NSScrollView.self, in: view).first(where: {
                $0.bounds.width > 300 && ($0.documentView?.bounds.height ?? 0) > 1000
            }), let doc = scroll.documentView else { fatalError("Missing transcript") }
            var rowY: CGFloat?
            func measure(_ stage: String, _ size: NSSize, _ marker: String, bottom: Bool) async throws {
                // Exercise a sequence of live resize steps as well as a single resize.
                if place == "Coral Bay", view.bounds.size != size {
                    let start = view.bounds.size
                    for step in 1...4 {
                        let fraction = CGFloat(step) / 5
                        panel.setContentSize(NSSize(width: start.width + (size.width - start.width) * fraction,
                                                    height: start.height + (size.height - start.height) * fraction))
                        try await Task.sleep(for: .milliseconds(20))
                    }
                }
                panel.setContentSize(size)
                try await settle()
                precondition(view.bounds.size == size)
                let rect = scroll.documentVisibleRect
                let gap = doc.bounds.maxY - rect.maxY
                let frames = await Task.detached { Self.frames(containing: marker) }.value
                let port = panel.convertToScreen(scroll.convert(scroll.bounds, to: nil))
                let top = NSScreen.screens[0].frame.maxY - port.maxY
                let relative = frames.map { $0.offsetBy(dx: -port.minX, dy: -top) }
                if follow, stage == "reading" { rowY = relative.first?.minY }
                if follow, stage == "after update" {
                    if let rowY, let frame = relative.first, abs(frame.minY - rowY) <= 1 {
                        print("Preserved row", rowY, frame.minY)
                    } else { failures.append("Moved reading row") }
                }
                let found = relative.contains { frame in
                    bottom ? frame.maxY <= port.height + 1 && frame.maxY > 0
                           : frame.minY < port.height && frame.maxY > 0
                }
                print(place, stage, size.width, "gap", gap, "height", port.height, "rows", relative)
                fflush(stdout)
                if !found || (bottom ? abs(gap) > 2 : gap < rect.height) { failures.append(place + stage) }
                let editor = descendants(NSTextField.self, in: view).first { $0.isEnabled && $0.isEditable }
                guard let editor else { fatalError("Missing composer") }
                let field = panel.convertToScreen(editor.convert(editor.bounds, to: nil))
                precondition(field.maxY <= port.minY + 1 && !field.isEmpty, "Composer \(field) and transcript \(port)")
            }
            if follow {
                let size = place == "Pine Ridge" ? wide : narrow
                store.setDraft("Unsent itinerary", in: support)
                panel.setContentSize(size)
                let data = support.appendingPathComponent("data")
                try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
                func append(_ id: String) async throws {
                    let update = ["chat": "first", "id": id, "text": fixture.reply + " " + id]
                    let json = try JSONSerialization.data(withJSONObject: ["checks": [], "updates": [update]])
                    try json.write(to: data.appendingPathComponent("mac-checks.json"))
                    await store.refreshChecks()
                    try await settle()
                    precondition(store.chats.first?.messages.last?.update == id)
                }
                try await settle()
                store.open(chat: "first", update: "message-23")
                try await settle()
                // Move the clip view off the programmatic center to exercise an actual reading offset.
                scroll.contentView.scroll(to: CGPoint(x: 0, y: scroll.documentVisibleRect.minY + 31))
                scroll.reflectScrolledClipView(scroll.contentView)
                try await measure("reading", size, "Day 12 at", bottom: false)
                let before = scroll.documentVisibleRect.minY
                try await append("first-update")
                let after = scroll.documentVisibleRect.minY
                print("Reading position", size.width, before, after)
                if abs(after - before) > 1 { failures.append("reading offset \(size.width)") }
                try await measure("after update", size, "Day 12 at", bottom: false)

                doc.scrollToVisible(NSRect(x: 0, y: doc.bounds.maxY - 1, width: 1, height: 1))
                try await measure("following", size, "first-update", bottom: true)
                try await append("second-update")
                try await measure("followed", size, "second-update", bottom: true)
                // An explicit older target must win even as another update arrives.
                store.open(chat: "first", update: "message-11")
                try await append("third-update")
                try await measure("explicit target", size, "Day 6 at", bottom: false)
                precondition(store.chats.first?.draft == "Unsent itinerary" && store.chats.last?.draft == draft)
                precondition(store.chats.first?.messages.count == 51 && store.target == nil)
                continue
            }
            for appended in [false, true] {
                if appended {
                    store.setDraft(fixture.prompt, in: support)
                    await store.send(in: support)
                    try await settle()
                    precondition(store.chats.first?.messages.last?.content == fixture.reply)
                }
                let line = appended ? fixture.reply : "evening shuttle at stop 24."
                doc.scrollToVisible(NSRect(x: 0, y: doc.bounds.maxY - 1, width: 1, height: 1))
                try await settle()
                try await measure("start", wide, line, bottom: true)
                try await measure("shrink", narrow, line, bottom: true)
                try await measure("widen", wide, line, bottom: true)
            }
            store.open(chat: "first", update: "message-23")
            try await settle()
            for size in [wide, narrow, wide] {
                try await measure("older", size, "Day 12 at", bottom: false)
            }
            guard let rail = descendants(NSScrollView.self, in: view).first(where: { $0.bounds.width < 206 }),
                  let sidebar = rail.documentView else { fatalError("Missing sidebar") }
            let rows = descendants(NSButton.self, in: sidebar).sorted {
                $0.convert($0.bounds, to: view).minY < $1.convert($1.bounds, to: view).minY
            }
            precondition(rows.count == 2)
            rows[0].performClick(nil)
            try await settle()
            precondition(descendants(NSTextField.self, in: view).contains { $0.stringValue == draft && $0.isEnabled })
            precondition(store.chats.first?.messages.count == 50)
        }
        precondition(failures.isEmpty, "Lost transcript anchors: \(failures)")
    }
}
