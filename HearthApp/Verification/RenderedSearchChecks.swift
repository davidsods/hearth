import AppKit
import SwiftUI

final class SearchTestApplication: NSApplication {
    weak var workspace: NSWindow?
    override var keyWindow: NSWindow? { workspace?.attachedSheet ?? workspace }
    override var mainWindow: NSWindow? { workspace }
}

@main @MainActor
struct RenderedSearchChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = SearchTestApplication.shared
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
    nonisolated static func frames(containing marker: String, buttonsOnly: Bool = false) -> [CGRect] {
        var matches: [CGRect] = []
        func visit(_ element: AXUIElement) {
            func attribute(_ name: String) -> CFTypeRef? {
                var value: CFTypeRef?
                AXUIElementCopyAttributeValue(element, name as CFString, &value)
                return value
            }
            let label = attribute("AXDescription") as? String ?? ""
            let value = attribute("AXValue") as? String ?? ""
            if (!buttonsOnly || attribute("AXRole") as? String == "AXButton"),
               (label.contains(marker) || value.contains(marker)),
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
        typealias Hit = MacWorkspace.SearchHit
        typealias Saved = MacWorkspace.SavedTranscript
        let phrases = ["chlorophyll breaks down", "In autumn, chlorophyll", "chlorophyll"]
        let readable = "In autumn, chlorophyll breaks down"
        var failures = 0
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            for index in 0...1 {
                let folder = index == 0 ? support : support.appendingPathComponent("workspace-chats/\(UUID())")
                var messages = [FirstLocalChatMessage]()
                for turn in 0..<24 {
                    let target = turn == 7 + index
                    messages.append(.init(role: "user", content: target ? fixture.prompt : "Day \(turn)"))
                    messages.append(.init(role: "assistant", content: target ? fixture.reply : "Morning \(index)"))
                }
                try FirstLocalChatHistory.write(messages, to: folder)
            }
            let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                       guardRoot: nil, python: root, runtime: .init(enabled: { false }))
            store.load()
            let original = store.create()!
            store.setDraft("Only unsent", in: original)
            let saved = Saved.readable(in: store.chats)
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            let panel = NSPanel(contentRect: NSRect(origin: CGPoint(x: -30000, y: -30000), size: size),
                                styleMask: [.titled, .nonactivatingPanel, .resizable], backing: .buffered, defer: false)
            panel.ignoresMouseEvents = true
            panel.alphaValue = 0
            panel.contentView = view
            (NSApp as! SearchTestApplication).workspace = panel
            panel.orderBack(nil)
            defer { panel.orderOut(nil); panel.contentView = nil }
            func settle() async throws {
                try await Task.sleep(for: .milliseconds(400))
                view.layoutSubtreeIfNeeded()
            }
            func key(_ window: NSWindow, _ text: String, _ code: UInt16 = 0,
                     _ flags: NSEvent.ModifierFlags = []) -> NSEvent {
                NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0,
                                 windowNumber: window.windowNumber, context: nil, characters: text,
                                 charactersIgnoringModifiers: text, isARepeat: false, keyCode: code)!
            }
            func type(_ window: NSWindow, _ text: String) async throws {
                for char in text { window.sendEvent(key(window, String(char))) }
                try await settle()
                precondition((window.firstResponder as? NSTextView)?.string == text, "typing \(text)")
            }
            func find(_ phrase: String) async throws -> NSWindow {
                precondition(panel.performKeyEquivalent(with: key(panel, "f", 3, .command)), "Find shortcut")
                try await settle()
                guard let sheet = panel.attachedSheet else { fatalError("Missing sheet") }
                precondition((sheet.firstResponder as? NSTextView)?.string == "")
                try await type(sheet, phrase)
                return sheet
            }
            func visible(_ marker: String) async throws {
                guard let scroll = descendants(NSScrollView.self, in: view).first(where: {
                    $0.bounds.width > 300 && ($0.documentView?.bounds.height ?? 0) > 1000
                }) else { fatalError("Missing transcript") }
                let frames = await Task.detached { Self.frames(containing: marker) }.value
                let port = panel.convertToScreen(scroll.convert(scroll.bounds, to: nil))
                let top = NSScreen.screens[0].frame.maxY - port.maxY
                let relative = frames.map { $0.offsetBy(dx: -port.minX, dy: -top) }

                precondition(relative.contains { $0.minY >= -1 && $0.maxY <= port.height + 1 && $0.height > 0 })
            }
            try await settle()
            precondition(view.bounds.size == size)
            for (i, phrase) in phrases.enumerated() {
                let hits = Hit.matches(phrase, in: saved)
                let sheet = try await find(phrase)
                let counts = await Task.detached {
                    [readable, "**chlorophyll**", "No matching messages"].map { Self.frames(containing: $0, buttonsOnly: $0 != "No matching messages").count }
                }.value
                print(size.width, "query", i, "hits", hits.count, "AX readable/raw/empty", counts)
                fflush(stdout)
                guard hits.count == 2, counts == [2, 0, 0] else {
                    failures += 1
                    sheet.sendEvent(key(sheet, "\u{1b}", 53))
                    try await settle()
                    continue
                }
                for (offset, hit) in hits.enumerated() {
                    precondition(hit.id.chat == store.chats[1 - offset].id && hit.id.offset == 17 - 2 * offset)
                    precondition(hit.excerpt.contains(readable) && hit.content == fixture.reply && hit.isCurrent(in: store.chats))
                }
                if i == 1 {
                    sheet.sendEvent(key(sheet, "\u{f701}", 125, .function))
                    try await settle()
                }
                sheet.sendEvent(key(sheet, "\r", 36))
                try await settle()
                precondition(panel.attachedSheet == nil)
                try await visible(readable)
                try await visible(i == 1 ? "Morning 0" : "Morning 1")
            }
            precondition(store.chats.last?.draft == "Only unsent" && Hit.matches("unsent", in: saved).isEmpty)
            if failures == 0 {
                var sample = store.chats
                sample[0].messages[15] = .init(role: "assistant", content: fixture.reply.replacingOccurrences(of: "**", with: ""))
                precondition(!Hit.matches(phrases[0], in: saved)[1].isCurrent(in: sample))
                sample[1].readable = false
                sample[0].messages = [.init(role: "user", content: "**literal** punctuation"),
                                      .init(role: "assistant", content: "Use \u{60}a**b**c\u{60} here"),
                                      .init(role: "assistant", content: "**unfinished"),
                                      .init(role: "assistant", content: "\u{60}\u{60}\u{60}\nx ** y\n\u{60}\u{60}\u{60}")]
                let controls = Saved.readable(in: sample)
                for word in ["**literal**", "a**b**c", "**unfinished", "x ** y"] {
                    precondition(Hit.matches(word, in: controls).count == 1)
                }
                for word in ["literal punctuation", "abc", "chlorophyll", "here **unfinished"] {
                    precondition(Hit.matches(word, in: controls).isEmpty)
                }
            }
        }
        precondition(failures == 0, "Search or excerpt mismatches: \(failures)")
    }
}
