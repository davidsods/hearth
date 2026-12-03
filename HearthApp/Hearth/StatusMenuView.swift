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

            if appState.daemonRunning {
                Button("Stop daemon") { appState.stopDaemon() }
            } else {
                Button("Start daemon") { appState.startDaemon() }
            }
            Button("Run health check") {
                Task { await appState.runDoctor() }
            }
            Button("Open logs folder") { appState.revealLogs() }
            Button("Open settings (.env)") { appState.revealEnv() }
            Button("Setup wizard…") {
                NotificationCenter.default.post(name: .hearthOpenOnboarding, object: nil)
            }

            Divider()
            Button("Quit Hearth") { NSApplication.shared.terminate(nil) }
        }
        .padding(12)
        .frame(width: 280)
        .onAppear {
            appState.refreshStatus()
        }
    }
}