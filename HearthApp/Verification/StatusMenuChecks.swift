import SwiftUI

@main @MainActor
struct StatusMenuChecks {
    struct Fixture: Decodable {
        let menu, advanced, uninstall: [String]
    }

    static func panel<V: View>(_ root: V, width: CGFloat, height: CGFloat) -> NSPanel {
        let panel = NSPanel(contentRect: NSRect(x: -30000, y: -30000, width: width, height: height),
                            styleMask: [.titled, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.ignoresMouseEvents = true
        panel.alphaValue = 0
        panel.contentView = NSHostingView(rootView: root)
        panel.orderBack(nil)
        return panel
    }

    static func controls(_ panel: NSPanel, _ expected: [String]) async throws -> [NSButton] {
        try await Task.sleep(for: .milliseconds(300))
        func buttons(_ node: NSView) -> [NSButton] {
            if let button = node as? NSButton { return [button] }
            return node.subviews.flatMap { buttons($0) }
        }
        let controls = buttons(panel.contentView!).sorted {
            $0.convert($0.bounds, to: nil).midY > $1.convert($1.bounds, to: nil).midY
        }
        precondition(controls.count == expected.count, "Unexpected controls for \(expected)")
        let names = await Task.detached { inspect() }.value
        precondition(expected.allSatisfy { names.contains($0) }, "Expected \(expected), AX buttons \(names)")
        panel.recalculateKeyViewLoop()
        for (button, title) in zip(controls, expected) {
            precondition(button.isEnabled && !button.isHiddenOrHasHiddenAncestor)
            precondition(button.visibleRect.height > 0 && button.nextKeyView != nil, title)
        }
        return controls
    }

    static func pressSpace(_ button: NSButton) {
        let window = button.window!
        func space(_ type: NSEvent.EventType) -> NSEvent {
            NSEvent.keyEvent(with: type, location: .zero, modifierFlags: [], timestamp: 0,
                             windowNumber: window.windowNumber, context: nil, characters: " ",
                             charactersIgnoringModifiers: " ", isARepeat: false, keyCode: 49)!
        }
        precondition(window.makeFirstResponder(button), "Cannot focus button")
        NSApp.postEvent(space(.keyUp), atStart: true)
        window.sendEvent(space(.keyDown))
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            do { try await verify() }
            catch { fatalError("AX check failed: \(error)") }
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
            if role == "AXButton" {
                let value = attribute("AXTitle") as? String ?? ""
                texts.append(label.isEmpty ? value : label)
            }
            for child in attribute("AXChildren") as? [AXUIElement] ?? [] {
                visit(child)
            }
        }
        visit(AXUIElementCreateApplication(getpid()))
        return texts
    }

    static func verify() async throws {
        let data = FileHandle.standardInput.readDataToEndOfFile()
        let fixture = try JSONDecoder().decode(Fixture.self, from: data)
        var received: [StatusMenuCommand] = []
        var workspace = 0, fixes = 0
        for running in [true, false] {
            let status = HearthStatusSnapshot(state: running ? .working : .needsAttention,
                                              summary: "Fixture", fixAction: "fixture",
                                              fixLabel: "Check setup", crashLoop: false)
            let window = panel(StatusMenuContent(
                hearthStatus: status, lastError: nil, workspaceAvailable: running, running: running,
                fix: { fixes += 1 }, openWorkspace: { workspace += 1 }, perform: { received.append($0) }
            ), width: 280, height: 340)
            defer { window.orderOut(nil) }
            let expected = running ? fixture.menu : ["Check setup", "Resume Hearth", "Hearth settings…", "Quit Hearth"]
            for button in try await controls(window, expected) { pressSpace(button) }
            precondition(received == [running ? .stopDaemon : .startDaemon, .openHearthSettings, .quit], "Received \(received)")
            received.removeAll()
        }
        precondition(workspace == 1 && fixes == 1)

        var connections = 0
        let settings = panel(SettingsContent(
            available: true, onboarding: false, openConnections: { connections += 1 },
            perform: { received.append($0) }
        ), width: 480, height: 380)
        defer { settings.orderOut(nil) }
        let general = ["Open Connections", "Advanced…", "Uninstall options…"]
        let first = try await controls(settings, general)
        pressSpace(first[0])
        precondition(connections == 1)
        pressSpace(first[1])
        let advanced = try await controls(settings, fixture.advanced)
        precondition(received.isEmpty)
        for button in advanced.dropFirst() { pressSpace(button) }
        precondition(received == [.runHealthCheck, .openLogsFolder, .openSettingsEnv, .openSetupWizard])
        received.removeAll()
        pressSpace(advanced[0])
        let home = try await controls(settings, general)
        pressSpace(home[2])
        let choices = try await controls(settings, fixture.uninstall)
        precondition(received.isEmpty)
        for button in choices.dropFirst() {
            precondition(button.keyEquivalent.isEmpty)
            pressSpace(button)
        }
        precondition(received == [.uninstallKeepData, .removeEverything])
        pressSpace(choices[0])
        _ = try await controls(settings, general)
        print("Verified status, Settings, Advanced and Uninstall with inert receivers")
    }
}
