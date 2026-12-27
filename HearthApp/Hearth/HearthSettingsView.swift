import SwiftUI

/// Shared by the two scenes. Keep a request until the single Workspace
/// window can consume it, including when it has not been created yet.
@MainActor @Observable
final class SettingsNavigation {
    private(set) var request: UUID?

    func openConnections(available: Bool, presentWorkspace: () -> Void) {
        guard available else { return }
        request = UUID()
        presentWorkspace()
    }

    func consume(_ id: UUID?, selectConnections: () -> Void) {
        guard let id, id == request else { return }
        request = nil
        selectConnections()
    }

    static func guidance(available: Bool, onboarding: Bool) -> String? {
        if available { return nil }
        if onboarding { return "Choose Advanced, then Setup wizard to finish setup." }
        return "Workspace is unavailable. Review Mac permissions in System Settings under Privacy & Security."
    }
}

struct HearthSettingsView: View {
    @EnvironmentObject private var appState: AppState
    let navigation: SettingsNavigation

    var body: some View {
        SettingsContent(available: appState.canOpenWorkspace, onboarding: appState.showOnboarding,
                        openConnections: {
            navigation.openConnections(available: appState.canOpenWorkspace) {
                NotificationCenter.default.post(name: .hearthOpenWorkspace, object: nil)
            }
        }, perform: { StatusMenuModel.perform($0, appState: appState) })
    }
}

struct SettingsContent: View {
    let available: Bool
    let onboarding: Bool
    let openConnections: () -> Void
    let perform: (StatusMenuCommand) -> Void
    @State private var page: StatusMenuCommand.Location = .menu

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            switch page {
            case .menu:
                Text("Hearth settings")
                    .font(.title2.bold())
                Text("Manage access to calendars, mail, folders and Mac notifications in Connections.")
                    .fixedSize(horizontal: false, vertical: true)
                if let message = SettingsNavigation.guidance(
                    available: available, onboarding: onboarding
                ) {
                    Text(message)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                } else {
                    Button("Open Connections", action: openConnections)
                }
                Divider()
                Button("Advanced…") { page = .advanced }
                Text("Health check, logs, configuration and setup wizard")
                    .foregroundStyle(.secondary)
                Divider()
                Button("Uninstall options…") { page = .uninstall }
            case .advanced, .uninstall:
                Button("Back to Settings") { page = .menu }
                Text(page == .advanced ? "Advanced" : "Uninstall")
                    .font(.title2.bold())
                // Only the menu section has a running-dependent command.
                let items = StatusMenuModel.menuItems(daemonRunning: false)
                ForEach(items.filter { $0.command.location == page }, id: \.command) { item in
                    if page == .uninstall {
                        Divider()
                        Text(item.command == .uninstallKeepData
                             ? "Remove the app and background services. Keep your data, settings, Telegram connection and models."
                             : "Remove the app, background services, Hearth data, logs, settings and credentials. Installer-managed software may also be removed. You choose separately whether to delete the installer’s model.")
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Button(item.title, role: page == .uninstall ? .destructive : nil) {
                        perform(item.command)
                    }
                    .disabled(!item.isEnabled)
                }
            }
            Spacer()
        }
        .padding(24)
        .frame(minWidth: 460, minHeight: 370)
        .onDisappear { page = .menu }
    }
}
