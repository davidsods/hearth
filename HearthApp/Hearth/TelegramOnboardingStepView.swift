#if os(macOS)
import AppKit
import SwiftUI

struct TelegramOnboardingStepView: View {
    @Binding var token: String
    @Binding var skipTelegram: Bool
    @Binding var pairingCode: String
    @Binding var allowlistReady: Bool
    @Binding var allowUnrestricted: Bool
    var devTestInstall: Bool

    @State private var validatedBotLine = ""
    @State private var validationError = ""
    @State private var validating = false
    @State private var tokenReady = false
    @State private var waitingForPair = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Telegram (your private channel)")
                .font(.headline)

            Text(
                "Hearth talks to you through a Telegram bot you create with BotFather. "
                    + "The token is stored only on this Mac and is never shown in logs."
            )
            .font(.caption)
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)

            GroupBox("Create your bot") {
                VStack(alignment: .leading, spacing: 8) {
                    Text("1. Open BotFather in Telegram")
                    Text("2. Send /newbot")
                    Text("3. Pick a display name, then a username ending in bot")
                    HStack(spacing: 12) {
                        Button("Open BotFather in Telegram") {
                            TelegramBotFatherLink.openBotFather()
                        }
                        Button("Telegram Web") {
                            TelegramBotFatherLink.openTelegramWeb()
                        }
                        .controlSize(.small)
                    }
                    Text("No Telegram app? Install it from the Mac App Store, or use Telegram Web above.")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                    Button("Get Telegram from the App Store") {
                        TelegramBotFatherLink.openTelegramDownload()
                    }
                    .controlSize(.small)
                }
                .font(.caption)
            }

            GroupBox("Paste your bot token") {
                VStack(alignment: .leading, spacing: 8) {
                    if TelegramTokenStore.isConfigured(), token.isEmpty {
                        Text(TelegramTokenStore.connectedStatusLine() ?? "Existing bot token on this Mac")
                            .font(.caption)
                            .foregroundStyle(.green)
                    }
                    SecureField("BotFather token", text: $token)
                        .textFieldStyle(.roundedBorder)
                        .accessibilityIdentifier("onboarding.telegram.token")
                    HStack(spacing: 12) {
                        Button("Paste from clipboard") {
                            if let clip = NSPasteboard.general.string(forType: .string) {
                                token = clip.trimmingCharacters(in: .whitespacesAndNewlines)
                            }
                        }
                        Button(validating ? "Checking…" : "Verify token") {
                            Task { await verifyToken() }
                        }
                        .disabled(validating || token.trimmingCharacters(in: .whitespaces).isEmpty)
                    }
                    if !validationError.isEmpty {
                        Text(validationError)
                            .font(.caption)
                            .foregroundStyle(.red)
                    } else if !validatedBotLine.isEmpty {
                        Label(validatedBotLine, systemImage: "checkmark.circle.fill")
                            .font(.caption)
                            .foregroundStyle(.green)
                    }
                }
            }

            if tokenReady, !skipTelegram, !(devTestInstall && allowUnrestricted) {
                GroupBox("Link your chat") {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("In Telegram, open a chat with your new bot and send:")
                            .font(.caption)
                        Text("/start \(pairingCode)")
                            .font(.system(.body, design: .monospaced))
                            .padding(6)
                            .background(Color.secondary.opacity(0.12))
                            .cornerRadius(6)
                            .accessibilityIdentifier("onboarding.telegram.pairing.command")
                        if waitingForPair {
                            Text("Waiting for your /start message…")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        } else if allowlistReady {
                            Label("Your Telegram chat is linked.", systemImage: "checkmark.circle.fill")
                                .foregroundStyle(.green)
                                .font(.caption)
                        }
                    }
                }
            }

            Toggle("Skip Telegram for now", isOn: $skipTelegram)
                .onChange(of: skipTelegram) { _, skipped in
                    if skipped {
                        allowlistReady = true
                        waitingForPair = false
                    } else {
                        refreshAllowlistReady()
                    }
                }

            if skipTelegram {
                Text("You can set up Telegram later from the menu bar → Setup wizard.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .task {
            bootstrapFromExistingInstall()
        }
        .task {
            await pollPairingLoop()
        }
        .onChange(of: allowUnrestricted) { _, _ in
            refreshAllowlistReady()
        }
        .onChange(of: token) { _, _ in
            validationError = ""
            validatedBotLine = ""
        }
    }

    private func bootstrapFromExistingInstall() {
        if token.isEmpty, let existing = TelegramTokenStore.loadToken() {
            token = existing
        }
        if pairingCode.isEmpty {
            pairingCode = TelegramPairingStore.generateCode()
        }
        tokenReady = TelegramTokenStore.isConfigured()
        refreshAllowlistReady()
    }

    private func refreshAllowlistReady() {
        if skipTelegram || (devTestInstall && allowUnrestricted) {
            allowlistReady = true
            waitingForPair = false
            return
        }
        let envIds = TelegramAllowlistStore.loadAllowedChatIdsFromEnv()
        let linked = !envIds.isEmpty || TelegramPairingStore.pairingCompletedOnDisk()
        allowlistReady = linked
        waitingForPair = tokenReady && !linked
    }

    private func verifyToken() async {
        validating = true
        validationError = ""
        validatedBotLine = ""
        defer { validating = false }
        let result = await TelegramGetMeClient.validate(token: token)
        guard result.ok else {
            validationError = result.errorMessage
            tokenReady = false
            refreshAllowlistReady()
            return
        }
        validatedBotLine = result.displayName
        do {
            try TelegramTokenStore.saveToken(token)
            tokenReady = true
            if pairingCode.isEmpty {
                pairingCode = TelegramPairingStore.generateCode()
            }
            if !(devTestInstall && allowUnrestricted) {
                try TelegramPairingStore.writePending(code: pairingCode)
                waitingForPair = true
            }
            refreshAllowlistReady()
        } catch {
            validationError = error.localizedDescription
        }
    }

    private func pollPairingLoop() async {
        while !Task.isCancelled {
            refreshAllowlistReady()
            if allowlistReady {
                waitingForPair = false
            }
            try? await Task.sleep(nanoseconds: 2_000_000_000)
        }
    }
}
#endif