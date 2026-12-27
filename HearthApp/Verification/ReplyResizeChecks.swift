import AppKit
import SwiftUI

@main @MainActor
struct ReplyResizeChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do {
                try await verify()
            } catch { fatalError("Reply check failed: \(error)") }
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
        let support = root.appendingPathComponent(UUID().uuidString)
        let message = FirstLocalChatMessage(role: "assistant", content: fixture.reply)
        let rendered = ReplyText(message)!.bodyText.string
        try FirstLocalChatHistory.write([.init(role: "user", content: fixture.prompt), message,
                                         .init(role: "user", content: "What remains?"),
                                         .init(role: "assistant", content: "Yellow pigments")], to: support)
        let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected request") },
                                   guardRoot: nil, python: root, runtime: .init(enabled: { false }))
        let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
        let panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 920, height: 640),
                            styleMask: [.titled, .nonactivatingPanel, .resizable], backing: .buffered, defer: false)
        panel.ignoresMouseEvents = true
        panel.contentView = view
        panel.center()
        panel.orderFront(nil)
        defer { panel.orderOut(nil); panel.contentView = nil }
        var failures = 0
        for step in 0...4 {
            let narrow = step % 2 == 1
            let size = narrow ? NSSize(width: 660, height: 420) : NSSize(width: 920, height: 640)
            if step > 0 {
                let start = view.bounds.size
                for i in 1...10 {
                    let t = CGFloat(i) / 10
                    panel.setContentSize(NSSize(width: start.width + (size.width - start.width) * t,
                                                height: start.height + (size.height - start.height) * t))
                    try await Task.sleep(for: .milliseconds(35))
                }
            }
            try await Task.sleep(for: .milliseconds(550))
            view.layoutSubtreeIfNeeded()
            precondition(panel.isVisible && view.bounds.size == size)
            guard let text = descendants(NSTextView.self, in: view).first(where: { $0.string == rendered }),
                  let layout = text.layoutManager, let container = text.textContainer else { fatalError("Reply missing") }
            layout.ensureLayout(for: container)
            let used = layout.usedRect(for: container)
            var lines = 0
            layout.enumerateLineFragments(forGlyphRange: layout.glyphRange(for: container)) { _, _, _, _, _ in
                lines += 1
            }
            let body = panel.convertToScreen(text.convert(text.bounds, to: nil))
            let top = NSScreen.screens[0].frame.maxY - body.maxY
            let rows = await Task.detached {
                [fixture.prompt, "chlorophyll", "What remains?", "Yellow pigments"].map { Self.frames(containing: $0) }
            }.value
            let frames = rows.compactMap { $0.first }
            print("step", step, "lines", lines, "body", top, body.height, "ink", used.height, "rows", frames.map { [$0.minY, $0.height] })
            fflush(stdout)
            precondition(frames.count == 4)
            // The combined AX row starts at the speaker. Reserve its 15 pt
            // label and at least 2 pt of the stack spacing above the reply.
            let gap = top - frames[1].minY
            if gap < 17 || top + used.height > frames[1].maxY + 1 ||
                used.height > body.height + 1 || lines != (narrow ? 2 : 1) ||
                !zip(frames, frames.dropFirst()).allSatisfy({ $0.maxY + 5 <= $1.minY }) {
                failures += 1
            }
        }
        precondition(failures == 0, "Overlapping or clipped reply at \(failures) sizes")
    }
}
