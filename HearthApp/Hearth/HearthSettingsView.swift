import SwiftUI

struct HearthSettingsView: View {
    @EnvironmentObject private var appState: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Hearth settings")
                .font(.title2.bold())
            Text(
                "Hearth runs the classic engine by default. Advanced engine selection is not exposed here."
            )
            .font(.caption)
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
            Divider()
            Button("Open Application Support folder") {
                appState.revealEnv()
            }
            Spacer()
        }
        .padding(24)
        .frame(minWidth: 420, minHeight: 220)
    }
}