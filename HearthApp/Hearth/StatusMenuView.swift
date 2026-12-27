import SwiftUI

struct StatusMenuView: View {
    @EnvironmentObject private var appState: AppState

    var body: some View {
        StatusMenuContent(hearthStatus: appState.hearthStatus, lastError: appState.lastError,
                          workspaceAvailable: MacWorkspace.enabled && !appState.showOnboarding,
                          running: appState.daemonRunning, fix: appState.applyPrimaryFix,
                          openWorkspace: {
            NotificationCenter.default.post(name: .hearthOpenWorkspace, object: nil)
        }, perform: { StatusMenuModel.perform($0, appState: appState) })
        .onAppear { appState.refreshStatus() }
    }
}

struct StatusMenuContent: View {
    let hearthStatus: HearthStatusSnapshot
    let lastError: String?
    let workspaceAvailable: Bool
    let running: Bool
    let fix: () -> Void
    let openWorkspace: () -> Void
    let perform: (StatusMenuCommand) -> Void

    private var statusColor: Color {
        switch hearthStatus.state {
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
                Text(hearthStatus.titleLine)
                    .font(.subheadline)
            }
            Text(hearthStatus.summary)
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(3)

            if hearthStatus.state == .needsAttention,
               let err = lastError,
               !err.isEmpty,
               err != hearthStatus.summary {
                Text(err)
                    .font(.caption2)
                    .foregroundStyle(.red)
                    .lineLimit(5)
            }

            if hearthStatus.state == .needsAttention,
               !hearthStatus.fixLabel.isEmpty {
                Button(hearthStatus.fixLabel) {
                    fix()
                }
            }

            Divider()

            if workspaceAvailable {
                Button("Open Workspace") {
                    openWorkspace()
                }
            }
            let menuItems = StatusMenuModel.menuItems(daemonRunning: running)
                .filter { $0.command.location == .menu }
            let primaryItems = menuItems.filter { $0.command != .quit }
            ForEach(primaryItems, id: \.command) { item in
                statusMenuButton(for: item)
                if item.command == .stopDaemon {
                    Text("Pausing stops the background service, including Telegram replies and scheduled checks.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }

            if let quitItem = menuItems.first(where: { $0.command == .quit }) {
                Divider()
                statusMenuButton(for: quitItem)
            }
        }
        .padding(12)
        .frame(width: 280)
    }

    @ViewBuilder
    private func statusMenuButton(for item: StatusMenuItemSpec) -> some View {
        if let reason = item.disabledReason, !item.isEnabled {
            Button(item.title) { }
                .disabled(true)
                .help(reason)
        } else {
            Button(item.title) {
                perform(item.command)
            }
        }
    }
}
