import SwiftUI

struct HearthSettingsView: View {
    @EnvironmentObject private var appState: AppState
    @State private var useNbEngine = false
    @State private var busy = false

    private var cutoverEnabled: Bool {
        HearthEngineStore.engineToggleAvailable()
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Hearth settings")
                .font(.title2.bold())
            if cutoverEnabled {
                Toggle("Use the new Hearth engine (beta)", isOn: $useNbEngine)
                    .disabled(busy)
                    .onChange(of: useNbEngine) { _, enabled in
                        guard !busy else { return }
                        busy = true
                        Task { @MainActor in
                            await appState.applyEngineSelection(enabled ? .nb : .legacy)
                            busy = false
                        }
                    }
                Text(
                    "Turning this on installs and runs hearth-nb with its own LaunchAgent; "
                        + "only one engine runs your Telegram bot at a time."
                )
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            }
            Divider()
            Button("Open Application Support folder") {
                appState.revealEnv()
            }
            Spacer()
        }
        .padding(24)
        .frame(minWidth: 420, minHeight: 220)
        .onAppear {
            useNbEngine = HearthEngineStore.effectiveKind() == .nb
        }
    }
}