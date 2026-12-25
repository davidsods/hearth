import SwiftUI

struct StatusMenuView: View {
    @EnvironmentObject private var appState: AppState

    private var statusColor: Color {
        switch appState.hearthStatus.state {
        case .working: return .green
        case .starting: return .yellow
        case .needsAttention: return .orange
        case .off: return .gray
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Hearth")
                .font(.headline)
            HStack {
                Circle()
                    .fill(statusColor)
                    .frame(width: 8, height: 8)
                Text(appState.hearthStatus.titleLine)
                    .font(.subheadline)
            }
            Text(appState.hearthStatus.summary)
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(3)

            if appState.hearthStatus.state == .needsAttention,
               let err = appState.lastError,
               !err.isEmpty,
               err != appState.hearthStatus.summary {
                Text(err)
                    .font(.caption2)
                    .foregroundStyle(.red)
                    .lineLimit(5)
            }

            if appState.hearthStatus.state == .needsAttention,
               !appState.hearthStatus.fixLabel.isEmpty {
                Button(appState.hearthStatus.fixLabel) {
                    appState.applyPrimaryFix()
                }
            }

            Divider()

            if MacWorkspace.enabled, !appState.showOnboarding {
                Button("Open Workspace") {
                    NotificationCenter.default.post(name: .hearthOpenWorkspace, object: nil)
                }
            }
            let menuItems = StatusMenuModel.menuItems(daemonRunning: appState.daemonRunning)
            let primaryItems = menuItems.filter { $0.command != .quit }
            ForEach(primaryItems, id: \.command) { item in
                statusMenuButton(for: item)
            }

            if let quitItem = menuItems.first(where: { $0.command == .quit }) {
                Divider()
                statusMenuButton(for: quitItem)
            }
        }
        .padding(12)
        .frame(width: 280)
        .onAppear {
            appState.refreshStatus()
        }
    }

    @ViewBuilder
    private func statusMenuButton(for item: StatusMenuItemSpec) -> some View {
        if let reason = item.disabledReason, !item.isEnabled {
            Button(item.title) { }
                .disabled(true)
                .help(reason)
        } else {
            Button(item.title) {
                StatusMenuModel.perform(item.command, appState: appState)
            }
        }
    }
}