import AppKit
import SwiftUI

final class CopyDraftApplication: NSApplication {
    weak var workspace: NSWindow?
    override var keyWindow: NSWindow? { workspace }
    override var mainWindow: NSWindow? { workspace }
}

@main @MainActor
struct CopyDraftChecks {
    struct Fixture: Decodable {
        let name, prompt, reply, label, clipboard: String
        let retry: Bool
    }

    static func main() {
        let app = CopyDraftApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            try await verify(app as! CopyDraftApplication)
            exit(0)
        }
        app.run()
    }

    // Query this process only. Leave the main thread free to service AX.
    nonisolated static func buttons() -> [(String, CGRect)] {
        var result: [(String, CGRect)] = []
        func visit(_ element: AXUIElement) {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            if attribute("AXRole") as? String == "AXButton",
               let label = attribute("AXDescription") as? String,
               let position = attribute("AXPosition"), let size = attribute("AXSize") {
                var actions: CFArray?
                AXUIElementCopyActionNames(element, &actions)
                var origin = CGPoint.zero, bounds = CGSize.zero
                if (actions as? [String])?.contains("AXPress") == true,
                   AXValueGetValue(position as! AXValue, .cgPoint, &origin),
                   AXValueGetValue(size as! AXValue, .cgSize, &bounds) {
                    result.append((label, CGRect(origin: origin, size: bounds)))
                }
            }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] { visit(child) }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return result
    }

    static func until<T>(_ description: String, _ condition: () async -> T?) async throws -> T {
        let clock = ContinuousClock()
        let deadline = clock.now + .seconds(2)
        repeat {
            if let value = await condition() { return value }
            try await Task.sleep(for: .milliseconds(20))
        } while clock.now < deadline
        fatalError("Timed out waiting for \(description)")
    }

    static func occurrences(of text: String, in view: NSView) -> Int {
        let visible = (view as? NSTextField)?.stringValue ?? (view as? NSTextView)?.string ?? ""
        let here = visible.components(separatedBy: text).count - 1
        return here + view.subviews.reduce(0) { $0 + occurrences(of: text, in: $1) }
    }

    static func verify(_ app: CopyDraftApplication) async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixtures = try JSONDecoder().decode([Fixture].self, from: FileHandle.standardInput.readDataToEndOfFile())
        for fixture in fixtures {
            let support = root.appendingPathComponent(fixture.name)
            try FirstLocalChatHistory.write([
                .init(role: "user", content: fixture.prompt),
                .init(role: "assistant", content: fixture.reply),
            ], to: support)
            let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                       guardRoot: nil, python: root, runtime: .init(enabled: { false }))
            store.load()
            var writes: [String] = []
            var succeeds = !fixture.retry
            var workspace = MacWorkspace(store: store, connectionStatus: { _, _ in fatalError("Unexpected permission request") })
            workspace.writeReply = { writes.append($0); return succeeds }
            let view = NSHostingView(rootView: workspace)
            let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: 800, height: 640),
                                styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            panel.alphaValue = 0
            panel.contentView = view
            app.workspace = panel
            panel.orderBack(nil)
            defer { panel.orderOut(nil); panel.contentView = nil }

            func press(_ label: String, copyAction: Bool = false) async throws {
                let frame = try await until("\(fixture.name) accessible \(label)") {
                    view.layoutSubtreeIfNeeded()
                    let available = await Task.detached { buttons() }.value
                    let matches = available.filter { $0.0.contains(label) }
                    guard let match = matches.first else { return nil as CGRect? }
                    precondition(matches.count == 1, "Expected one accessible \(label)")
                    if copyAction {
                        precondition(available.filter { $0.0.hasPrefix("Copy ") }.count == 1)
                    }
                    return match.1
                }
                let point = panel.convertPoint(fromScreen: CGPoint(x: frame.midX, y: NSScreen.screens[0].frame.maxY - frame.midY))
                precondition(view.bounds.contains(view.convert(point, from: nil)), "Offscreen \(label)")
                func mouse(_ type: NSEvent.EventType) -> NSEvent {
                    NSEvent.mouseEvent(with: type, location: point, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                       windowNumber: panel.windowNumber, context: nil, eventNumber: 1, clickCount: 1, pressure: 1)!
                }
                app.postEvent(mouse(.leftMouseUp), atStart: false)
                panel.sendEvent(mouse(.leftMouseDown))
            }

            try await press(String(fixture.prompt.prefix(12)))
            try await press(fixture.label, copyAction: true)
            _ = try await until("\(fixture.name) clipboard write") { writes.first }
            precondition(writes == [fixture.clipboard], "\(fixture.name) clipboard mismatch: \(writes)")
            if fixture.label == "Copy draft" {
                let firstLine = String(fixture.clipboard.prefix { !$0.isNewline })
                precondition(occurrences(of: firstLine, in: view) == 1,
                             "\(fixture.name) should display the draft once")
            }
            if fixture.retry {
                succeeds = true
                try await press("Copy failed, retry draft", copyAction: true)
                _ = try await until("retry clipboard write") { writes.count == 2 ? writes.last : nil }
                precondition(writes == [fixture.clipboard, fixture.clipboard])
                _ = try await until("Copy draft restored after retry") {
                    await Task.detached { buttons().first { $0.0.hasPrefix("Copy draft") } }.value
                }
            }
            print("\(fixture.name) passed")
        }
    }
}
