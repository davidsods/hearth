import SwiftUI

struct OnboardingView: View {
    @EnvironmentObject private var appState: AppState
    @State private var step = 0
    @State private var config = OnboardingStore.initial()
    @State private var ollamaOK = false
    @State private var imessagePermissionsOK = false
    @State private var busy = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            header
            TabView(selection: $step) {
                welcomeStep.tag(0)
                ollamaStep.tag(1)
                telegramStep.tag(2)
                if !config.devTestInstall {
                    imessageStep.tag(3)
                    installStep.tag(4)
                } else {
                    installStep.tag(3)
                }
            }
            .tabViewStyle(.automatic)
            .frame(maxHeight: 420)

            if let err = appState.lastError {
                Text(err)
                    .font(.caption)
                    .foregroundStyle(.red)
                    .lineLimit(3)
            }

            HStack {
                if step > 0 {
                    Button("Back") { step -= 1 }
                        .accessibilityLabel("Back")
                        .accessibilityIdentifier("onboarding.back")
                }
                Spacer()
                let lastStep = config.devTestInstall ? 3 : 4
                if step < lastStep {
                    Button("Continue") { step += 1 }
                        .keyboardShortcut(.defaultAction)
                        .disabled(continueDisabled)
                        .accessibilityLabel("Continue")
                        .accessibilityIdentifier("onboarding.continue")
                } else {
                    let installTitle = busy ? "Working…" : "Install & start"
                    Button(installTitle) {
                        busy = true
                        Task {
                            await appState.bootstrapAndStart(config: config)
                            busy = false
                        }
                    }
                    .disabled(busy)
                    .accessibilityLabel(installTitle)
                    .accessibilityIdentifier(busy ? "onboarding.install.working" : "onboarding.install.start")
                }
            }
        }
        .padding(24)
        .task {
            ollamaOK = await OllamaService.isReachable()
        }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("Hearth setup")
                .font(.title2.bold())
            Text("Private assistant on your Mac mini — no cloud LLM, no Docker.")
                .font(.subheadline)
                .foregroundStyle(.secondary)
        }
    }

    private var welcomeStep: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("What you’ll need")
                .font(.headline)
            Text("• Ollama running with a chat model\n• Optional: Telegram bot token or iMessage permissions\n• About one minute — we handle the Python venv for you")
            Text("Hearth repo path")
                .font(.headline)
                .padding(.top, 8)
            TextField("Path to hearth git checkout", text: repoPathBinding)
                .textFieldStyle(.roundedBorder)
            Text("Used to install the daemon into Application Support.")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var ollamaStep: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Image(systemName: ollamaOK ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                    .foregroundStyle(ollamaOK ? .green : .orange)
                Text(ollamaOK ? "Ollama is reachable on this Mac" : "Start Ollama (ollama serve), then retry")
            }
            Button("Check again") {
                Task { ollamaOK = await OllamaService.isReachable() }
            }
            Text("Model name")
                .font(.headline)
            TextField("e.g. llama3.2", text: $config.ollamaModel)
                .textFieldStyle(.roundedBorder)
            Text("Use a model you’ve already pulled (`ollama pull <name>`). Hearth does not call cloud APIs.")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var continueDisabled: Bool {
        if step == 1 && !ollamaOK { return true }
        if step == 3 && !config.devTestInstall && !imessagePermissionsOK { return true }
        return false
    }

    private var imessageStep: some View {
        IMessageOnboardingStepView(
            skipIMessage: $config.skipIMessageForNow,
            permissionsReady: $imessagePermissionsOK
        )
    }

    private var telegramStep: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(config.devTestInstall ? "Telegram (required for this test)" : "Telegram (optional now)")
                .font(.headline)
            Text(
                config.devTestInstall
                    ? "This install is Telegram-only. Create a bot with @BotFather, paste the token below, then message Hello to your bot."
                    : "Messaging-first is the product goal. For now, Telegram is the supported channel. You can skip and add a BotFather token later in Settings — the daemon stays off until a token is set."
            )
                .fixedSize(horizontal: false, vertical: true)
            if !config.devTestInstall {
                Toggle("I’ll configure Telegram later", isOn: $config.skipTelegramForNow)
            }
            if !config.skipTelegramForNow {
                SecureField("BotFather token", text: $config.telegramToken)
                    .textFieldStyle(.roundedBorder)
                TextField("Allowed chat IDs (comma-separated)", text: $config.allowedChatIds)
                    .textFieldStyle(.roundedBorder)
                Toggle("Allow any chat (local dogfooding only)", isOn: $config.allowUnrestricted)
            }
        }
    }

    private var installStep: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Ready to install")
                .font(.headline)
            Label("Creates ~/Library/Application Support/Hearth", systemImage: "folder")
            Label("Registers LaunchAgent com.hearth.daemon", systemImage: "gearshape")
            Label("Runs hearth-daemon under your user (no root)", systemImage: "person")
            Text("After install, use the menu bar flame icon for status and logs.")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var repoPathBinding: Binding<String> {
        Binding(
            get: { config.repoRootURL.path },
            set: { config.repoRootURL = URL(fileURLWithPath: $0, isDirectory: true) }
        )
    }
}