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
        if onboarding { return "Choose Setup wizard from the Hearth menu to finish setup." }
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
        }, revealEnv: { appState.revealEnv() })
    }
}

struct SettingsContent: View {
    let available: Bool
    let onboarding: Bool
    let openConnections: () -> Void
    let revealEnv: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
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
            Button("Advanced: Show .env in Finder", action: revealEnv)
            Spacer()
        }
        .padding(24)
        .frame(minWidth: 420, minHeight: 220)
    }
}
