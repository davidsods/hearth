import AppKit
import Combine
import SwiftUI

@MainActor
final class StatusBarController: NSObject {
    private var statusItem: NSStatusItem?
    private var popover: NSPopover?
    private var cancellables = Set<AnyCancellable>()
    private weak var appState: AppState?

    func install(appState: AppState) {
        guard statusItem == nil else { return }
        self.appState = appState

        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        statusItem = item
        if let button = item.button {
            updateButtonImage(button, symbolName: appState.statusIcon)
            button.action = #selector(statusItemClicked(_:))
            button.target = self
            button.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }

        appState.$hearthStatus
            .combineLatest(appState.$showOnboarding)
            .receive(on: RunLoop.main)
            .sink { [weak self] _, _ in
                guard let self, let button = self.statusItem?.button, let appState = self.appState else { return }
                self.updateButtonImage(button, symbolName: appState.statusIcon)
            }
            .store(in: &cancellables)
    }

    func toggleStatusMenu() {
        if FirstLaunch.isActive() { return HearthAppDelegate.presentOnboarding() }
        guard let button = statusItem?.button else { return }
        if let popover, popover.isShown {
            popover.performClose(nil)
            return
        }
        showStatusMenu(relativeTo: button)
    }

    @objc private func statusItemClicked(_ sender: NSStatusBarButton) {
        toggleStatusMenu()
    }

    private func showStatusMenu(relativeTo button: NSStatusBarButton) {
        guard let appState else { return }
        appState.refreshStatus()

        let popover = self.popover ?? NSPopover()
        popover.behavior = .transient
        popover.contentSize = NSSize(width: 280, height: 340)
        popover.contentViewController = NSHostingController(
            rootView: StatusMenuView().environmentObject(appState)
        )
        self.popover = popover
        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func updateButtonImage(_ button: NSStatusBarButton, symbolName: String) {
        let image = NSImage(systemSymbolName: symbolName, accessibilityDescription: "Hearth")
        image?.isTemplate = true
        button.image = image
    }
}