#if os(macOS)
import SwiftUI

struct IMessageOnboardingStepView: View {
    @Binding var skipIMessage: Bool
    @Binding var permissionsReady: Bool
    @State private var status = IMessagePermissionStatus(
        fullDiskAccessOK: false,
        automationOK: false,
        chatDBDetail: "Not checked yet",
        automationDetail: "Not checked yet"
    )
    @State private var checking = false

    private let checker = IMessagePermissionChecker()

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("iMessage on this Mac")
                .font(.headline)

            Text(
                "Hearth can reply through the built-in Messages app — nothing goes through the cloud. "
                    + "Apple requires two privacy permissions on your Mac:"
            )
            .fixedSize(horizontal: false, vertical: true)

            permissionCard(
                title: "Full Disk Access",
                systemImage: "externaldrive.fill.badge.checkmark",
                why: "Lets Hearth read Messages’ chat.db file so it can see incoming texts you want answered.",
                steps: "System Settings → Privacy & Security → Full Disk Access → turn on the Hearth toggle.",
                ok: status.fullDiskAccessOK,
                detail: status.chatDBDetail,
                settingsURL: IMessageSystemSettingsLink.fullDiskAccess
            )

            permissionCard(
                title: "Automation → Messages",
                systemImage: "message.fill",
                why: "Lets Hearth tell the Messages app to send replies on your behalf.",
                steps: "System Settings → Privacy & Security → Automation → Hearth → enable Messages.",
                ok: status.automationOK,
                detail: status.automationDetail,
                settingsURL: IMessageSystemSettingsLink.automation
            )

            HStack(spacing: 12) {
                Button(checking ? "Checking…" : "Verify permissions") {
                    Task { await runCheck() }
                }
                .disabled(checking || skipIMessage)

                Button("Trigger Automation prompt") {
                    Task {
                        await checker.triggerAutomationPrompt()
                        await runCheck()
                    }
                }
                .disabled(skipIMessage)
            }

            Toggle("Skip iMessage for now", isOn: $skipIMessage)
                .onChange(of: skipIMessage) { _, skipped in
                    if skipped {
                        status = IMessagePermissionStatus(
                            fullDiskAccessOK: false,
                            automationOK: false,
                            chatDBDetail: "Skipped — you can enable iMessage later in Settings.",
                            automationDetail: "Skipped."
                        )
                        syncContinueState()
                    } else {
                        Task { await runCheck() }
                    }
                }

            if skipIMessage {
                Text("You can turn on iMessage later from the menu bar → Setup wizard.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else if status.allGranted {
                Label("Both permissions look good.", systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
            } else {
                Text("Grant both permissions, then tap **Verify permissions** before continuing.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .task {
            if !skipIMessage {
                await runCheck()
            }
        }
    }

    @ViewBuilder
    private func permissionCard(
        title: String,
        systemImage: String,
        why: String,
        steps: String,
        ok: Bool,
        detail: String,
        settingsURL: URL
    ) -> some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Image(systemName: systemImage)
                        .foregroundStyle(ok ? .green : .orange)
                    Text(title)
                        .font(.subheadline.bold())
                    Spacer()
                    Image(systemName: ok ? "checkmark.circle.fill" : "circle")
                        .foregroundStyle(ok ? .green : .secondary)
                }
                Text(why)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Text(steps)
                    .font(.caption)
                Text(detail)
                    .font(.caption2)
                    .foregroundStyle(ok ? .green : .primary)
                Button("Open \(title) in System Settings…") {
                    IMessageSystemSettingsLink.open(settingsURL)
                }
                .controlSize(.small)
            }
        }
    }

    private func runCheck() async {
        checking = true
        defer { checking = false }
        status = await checker.evaluate()
        syncContinueState()
    }

    private func syncContinueState() {
        permissionsReady = skipIMessage || status.allGranted
    }
}
#endif