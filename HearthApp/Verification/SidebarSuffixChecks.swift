import AppKit
import SwiftUI

@main @MainActor
struct SidebarSuffixChecks {
    struct Fixture: Decodable {
        let titles: [String]
        let reply: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Sidebar title check failed: \(error)") }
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
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        precondition(fixture.titles.count == 4)
        var counts: [Int] = []
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let panel = NSPanel(contentRect: NSRect(origin: NSPoint(x: -30000, y: -30000), size: size),
                                styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.alphaValue = 0
            panel.ignoresMouseEvents = true
            defer { panel.orderOut(nil) }
            func render(_ titles: [String], controls: Bool) async throws -> Data {
                let support = root.appendingPathComponent(UUID().uuidString)
                let directory = support.appendingPathComponent("workspace-chats")
                if controls {
                    for _ in 0..<2 {
                        let chat = directory.appendingPathComponent(UUID().uuidString)
                        try FileManager.default.createDirectory(at: chat, withIntermediateDirectories: true)
                        try Data("{".utf8).write(to: FirstLocalChatHistory.file(in: chat))
                    }
                }
                for title in titles {
                    try FirstLocalChatHistory.write([.init(role: "user", content: title),
                                                     .init(role: "assistant", content: fixture.reply)],
                                                    to: directory.appendingPathComponent(UUID().uuidString))
                }
                let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                           guardRoot: nil, python: root, runtime: .init(enabled: { false }))
                store.load()
                let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
                panel.contentView = view
                panel.setContentSize(size)
                panel.orderBack(nil)
                try await Task.sleep(for: .milliseconds(350))
                view.layoutSubtreeIfNeeded()
                precondition(view.bounds.size == size)
                let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
                view.cacheDisplay(in: view.bounds, to: bitmap)
                let scale = CGFloat(bitmap.pixelsWide) / size.width
                let rail = bitmap.cgImage!.cropping(to: CGRect(x: 0, y: 0, width: 206 * scale,
                                                               height: CGFloat(bitmap.pixelsHigh)))!
                let pixels = NSBitmapImageRep(cgImage: rail).representation(using: .png, properties: [:])!
                if controls {
                    try pixels.write(to: root.appendingPathComponent("rail-\(Int(size.width)).png"))
                    let names = await Task.detached { inspect() }.value
                    let rows = names.filter { $0.hasPrefix("button:Plan a walking tour") }
                    precondition(rows == fixture.titles.reversed().map { "button:" + $0 })
                    for title in ["Packing list", "Unavailable Chat"] {
                        for index in 1...2 { precondition(names.contains("button:\(title), \(index) of 2")) }
                    }
                    let first = store.chats.first { $0.title == fixture.titles[0] }!
                    store.setDraft("Synthetic draft", in: first.id)
                    for title in fixture.titles {
                        let chat = store.chats.first { $0.title == title }!
                        store.open(chat: chat.id.lastPathComponent, update: "latest")
                        try await Task.sleep(for: .milliseconds(250))
                        let labels = await Task.detached { inspect() }.value
                        precondition(store.target == nil && labels.contains("text:" + title), "Expected \(title), got \(labels)")
                        precondition(chat.draft == (chat.id == first.id ? "Synthetic draft" : ""))
                    }
                }
                return pixels
            }
            // Identical position and selection. Only the suffix varies, and the detail heading is excluded.
            var images = Set<Data>()
            for title in fixture.titles { images.insert(try await render([title], controls: false)) }
            counts.append(images.count)
            _ = try await render(["Packing list", "Packing list"] + fixture.titles, controls: true)
        }
        precondition(counts == [4, 4], "Distinct sidebar renders by size: \(counts)")
    }
}
