import SwiftUI

struct StatusMenuView: View {
    @EnvironmentObject private var appState: AppState
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Hearth")
                .font(.headline)
            HStack {
                Circle()
                    .fill(appState.daemonRunning ? Color.green : Color.orange)
                    .frame(width: 8, height: 8)
                Text(appState.daemonRunning ? "Daemon running" : "Daemon stopped")
                    .font(.subheadline)
            }
            Text(appState.doctorSummary)
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(2)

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
            Button("Setup wizard…") { openWindow(id: "onboarding") }

            Divider()
            Button("Quit Hearth") { NSApplication.shared.terminate(nil) }
        }
        .padding(12)
        .frame(width: 280)
        .onAppear {
            appState.refreshStatus()
            if appState.showOnboarding {
                openWindow(id: "onboarding")
            }
        }
    }
}