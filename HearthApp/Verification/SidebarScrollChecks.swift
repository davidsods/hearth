import AppKit
import SwiftUI

@main @MainActor
struct SidebarScrollChecks {
    struct Fixture: Decodable {
        let prompt, reply: String
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("Sidebar scroll check failed: \(error)") }
            exit(0)
        }
        app.run()
    }

    static func descendants<T: NSView>(_ type: T.Type, in view: NSView) -> [T] {
        view.subviews.compactMap { $0 as? T } + view.subviews.flatMap { descendants(type, in: $0) }
    }

    static func verify() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let fixture = try JSONDecoder().decode(Fixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
        var missed: [Int] = []
        for size in [NSSize(width: 660, height: 420), NSSize(width: 920, height: 640)] {
            let support = root.appendingPathComponent(UUID().uuidString)
            for index in 1...24 {
                let dir = support.appendingPathComponent("workspace-chats/\(UUID())")
                try FirstLocalChatHistory.write([.init(role: "user", content: "\(fixture.prompt) \(index)"),
                                                 .init(role: "assistant", content: fixture.reply)], to: dir)
            }
            let store = WorkspaceChats(support: support, reply: { _ in fatalError("Unexpected send") },
                                       guardRoot: nil, python: root, runtime: .init(enabled: { false }))
            store.load()
            let old = store.chats.first!
            let draft = "Keep this route for later"
            store.setDraft(draft, in: old.id)
            let view = NSHostingView(rootView: MacWorkspace(store: store) { _, _ in fatalError("Permission") })
            let window = NSWindow(contentRect: NSRect(origin: .zero, size: size),
                                  styleMask: [.borderless], backing: .buffered, defer: false)
            window.contentView = view
            func settle() async throws {
                try await Task.sleep(for: .milliseconds(400))
                view.layoutSubtreeIfNeeded()
                precondition(!window.isVisible && view.bounds.size == size)
            }
            try await settle()
            guard let rail = descendants(NSScrollView.self, in: view).first(where: {
                $0.bounds.width < 206 && ($0.documentView?.bounds.height ?? 0) > size.height
            }), let document = rail.documentView else { fatalError("Missing scrollable rail") }
            func rows() -> [NSButton] {
                descendants(NSButton.self, in: document).sorted {
                    $0.convert($0.bounds, to: view).minY < $1.convert($1.bounds, to: view).minY
                }
            }
            func frame(_ button: NSButton) -> NSRect { button.convert(button.bounds, to: document) }
            func browse() async throws {
                let oldest = rows().last!
                document.scrollToVisible(frame(oldest))
                try await settle()
                precondition(rail.documentVisibleRect.contains(frame(oldest)))
                oldest.performClick(nil)
                try await settle()
                precondition(descendants(NSTextField.self, in: view).contains { $0.stringValue == draft })
            }
            precondition(rows().count == 24)
            try await browse()
            guard let create = descendants(NSButton.self, in: view).first(where: { $0.keyEquivalent == "n" })
            else { fatalError("Missing New Chat") }
            create.performClick(nil)
            try await settle()
            precondition(rows().count == 25 && store.chats.count == 25)
            let new = store.chats.last!
            precondition(new.messages.isEmpty && new.draft.isEmpty && !new.sending)
            let top = rows().first!
            let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
            view.cacheDisplay(in: view.bounds, to: bitmap)
            let scale = CGFloat(bitmap.pixelsWide) / size.width
            let image = bitmap.cgImage!.cropping(to: CGRect(x: 0, y: 0, width: 206 * scale,
                                                            height: CGFloat(bitmap.pixelsHigh)))!
            let pixels = NSBitmapImageRep(cgImage: image)
            try pixels.representation(using: .png, properties: [:])!.write(
                to: root.appendingPathComponent("new-\(Int(size.width)).png"))
            // Sample the selection fill inside the leading padding, clear of the icon.
            let rect = top.convert(top.bounds, to: view)
            let visible = rail.documentVisibleRect.contains(frame(top))
            let color = visible ? pixels.colorAt(x: Int((rect.minX + 4) * scale),
                                                 y: Int(rect.midY * scale))?.usingColorSpace(.sRGB) : nil
            let blue = color.map { $0.blueComponent > 0.7 && $0.redComponent < 0.4 } ?? false
            if !visible || !blue { missed.append(Int(size.width)) }
            try await browse()
            precondition(!rail.documentVisibleRect.intersects(frame(top)))
            precondition(store.chats.first?.draft == draft && store.chats.last?.draft == "")
        }
        precondition(missed.isEmpty, "New Chat not fully visible and highlighted at widths: \(missed)")
    }
}
