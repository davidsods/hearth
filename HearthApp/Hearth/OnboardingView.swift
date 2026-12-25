import SwiftUI

struct OnboardingView: View {
    @EnvironmentObject private var appState: AppState
    @State private var config = OnboardingStore.initial()
    @State private var detection = OnboardingDetectionResult(
        repoReady: false,
        ollamaReachable: false,
        modelReady: false,
        telegramReady: false,
        venvReady: false,
        daemonHealthy: false,
        envFileReady: false
    )
    @State private var editRepo = false
    @State private var editOllama = false
    @State private var editTelegram = false
    @State private var busy = false
    @State private var didRunBootstrap = false
    @State private var preflight: MacPreflightReport?
    @State private var checkingOllama = false
    @State private var didEditModel = false
    @State private var pullProgressLine: String?
    @State private var modelPullInFlight = false

    private var installBlocked: Bool {
        guard let preflight else { return false }
        return !preflight.canProceed
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            header
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    macPreflightSection
                    repoSection
                    ollamaSection
                    telegramSection
                    installSection
                }
            }
            .frame(maxHeight: 420)

            if let err = appState.lastError {
                Text(err)
                    .font(.caption)
                    .foregroundStyle(.red)
                    .lineLimit(4)
            }

            footerActions
        }
        .padding(24)
        .task {
            await refreshOllamaSetup()
            await runAutomaticFlowIfNeeded()
        }
    }

    @ViewBuilder
    private var macPreflightSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Your Mac")
                .font(.headline)
            if let preflight {
                Text(preflight.headline)
                    .font(.subheadline.bold())
                    .foregroundStyle(preflight.canProceed ? Color.primary : Color.red)
                Text(preflight.message)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                if let hint = preflight.fixHint, !hint.isEmpty {
                    Text(hint)
                        .font(.caption)
                        .foregroundStyle(.orange)
                }
                if preflight.canProceed {
                    let size = String(format: "%.1f", preflight.downloadSizeGib)
                    Text("Download size: about \(size) GB for model \(preflight.chosenModel).")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                if let pullProgressLine, !pullProgressLine.isEmpty {
                    Text(pullProgressLine)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                        .accessibilityIdentifier("onboarding.model.pull.progress")
                } else if modelPullInFlight {
                    Text("Downloading the model…")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            } else {
                Text("Checking whether this Mac can run Hearth…")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .accessibilityIdentifier("onboarding.mac.preflight")
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("Hearth setup")
                .font(.title2.bold())
            Text("Private assistant on your Mac — no cloud LLM, no Docker.")
                .font(.subheadline)
                .foregroundStyle(.secondary)
        }
    }

    private var repoSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            let bundled = HearthPaths.shared.usesBundledDaemon()
            let detail: String = {
                if detection.repoReady {
                    return bundled ? "Daemon bundled inside Hearth.app" : config.repoRootURL.path
                }
                return bundled
                    ? "Bundled daemon payload missing — reinstall Hearth.app"
                    : "Path to hearth sources (git checkout)"
            }()
            onboardingCheckRow(
                title: "Hearth daemon",
                detail: detail,
                complete: detection.repoReady,
                editAction: { editRepo.toggle() }
            )
            if !bundled && (editRepo || !detection.repoReady) {
                TextField("Path to hearth git checkout", text: repoPathBinding)
                    .textFieldStyle(.roundedBorder)
                    .onChange(of: config.repoRootURL) { _, _ in
                        Task { await refreshDetection() }
                    }
            }
        }
    }

    private var ollamaSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            let detail: String = {
                if detection.modelReady { return "Ollama running — model \(config.ollamaModel) available" }
                if detection.ollamaReachable { return "Ollama reachable; confirm model name" }
                return "Start Ollama, then refresh"
            }()
            onboardingCheckRow(
                title: "Ollama model",
                detail: detail,
                complete: detection.modelReady,
                editAction: { editOllama.toggle() }
            )
            if editOllama || !detection.modelReady || installBlocked {
                Button("Check again") {
                    Task {
                        if MacPreflightService.checkAgainRunsPreflightAndPull() {
                            await refreshOllamaSetup()
                        } else {
                            await refreshDetection()
                        }
                    }
                }
                .disabled(checkingOllama)
            }
            if editOllama || !detection.modelReady {
                TextField("Model name", text: ollamaModelBinding)
                    .textFieldStyle(.roundedBorder)
                    .onChange(of: config.ollamaModel) { _, _ in
                        Task { await refreshDetection() }
                    }
            }
        }
    }

    private var telegramSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            let masked = TelegramTokenStore.connectedStatusLine()
            let detail = masked ?? "BotFather token for Telegram channel"
            onboardingCheckRow(
                title: "Telegram",
                detail: detail,
                complete: detection.telegramReady,
                editAction: { editTelegram.toggle() }
            )
            if editTelegram || !detection.telegramReady {
                if config.devTestInstall {
                    Text("Paste only if you do not have a preserved token.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                SecureField("BotFather token", text: $config.telegramToken)
                    .textFieldStyle(.roundedBorder)
                    .onChange(of: config.telegramToken) { _, _ in
                        Task { await refreshDetection() }
                    }
                TextField("Allowed chat IDs (comma-separated)", text: $config.allowedChatIds)
                    .textFieldStyle(.roundedBorder)
                Toggle("Allow any chat (local dogfooding only)", isOn: $config.allowUnrestricted)
            }
        }
    }

    private var installSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Ready to install")
                .font(.headline)
            if detection.readyToFinish {
                Label("Daemon is already running", systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
            } else {
                Label("Creates ~/Library/Application Support/Hearth", systemImage: "folder")
                Label("Registers LaunchAgent com.hearth.daemon", systemImage: "gearshape")
                Label("Runs hearth-daemon under your user (no root)", systemImage: "person")
            }
            Text("After install, use the menu bar flame icon for status and logs.")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var footerActions: some View {
        HStack {
            Spacer()
            if detection.readyToFinish && !busy {
                Button("Finish") {
                    Task { await finishIfDaemonHealthy() }
                }
                .keyboardShortcut(.defaultAction)
                .accessibilityLabel("Finish")
                .accessibilityIdentifier("onboarding.install.start")
            } else {
                let installTitle = busy ? "Working…" : "Install & start"
                Button(installTitle) {
                    busy = true
                    Task {
                        await appState.bootstrapAndStart(config: config)
                        busy = false
                        await refreshDetection()
                    }
                }
                .disabled(busy || checkingOllama || !detection.prerequisitesMet || installBlocked)
                .keyboardShortcut(.defaultAction)
                .accessibilityLabel(installTitle)
                .accessibilityIdentifier(busy ? "onboarding.install.working" : "onboarding.install.start")
            }
        }
    }

    private func onboardingCheckRow(
        title: String,
        detail: String,
        complete: Bool,
        editAction: @escaping () -> Void
    ) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: complete ? "checkmark.circle.fill" : "circle")
                .foregroundStyle(complete ? .green : .secondary)
            VStack(alignment: .leading, spacing: 2) {
                HStack {
                    Text(title).font(.headline)
                    Spacer()
                    Button("Edit", action: editAction)
                        .font(.caption)
                }
                Text(detail)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(3)
            }
        }
    }

    private func refreshDetection() async {
        detection = await OnboardingDetection.evaluate(config: config)
    }

    private func refreshOllamaSetup() async {
        guard !checkingOllama else { return }
        checkingOllama = true
        defer { checkingOllama = false }
        pullProgressLine = nil

        var working = config
        OnboardingDetection.applyInstallState(&working)
        let selected = MacPreflightService.retryPreflightModel(
            selectedModel: config.ollamaModel, userEdited: didEditModel
        )
        let report = await MacPreflightService.evaluate(
            repoRoot: working.repoRootURL, selectedModel: selected
        )
        if let report {
            preflight = report
            if report.canProceed, !report.chosenModel.isEmpty, !didEditModel {
                config.ollamaModel = report.chosenModel
            }
        }
        await refreshDetection()
        if let report { await pullChosenModelIfNeeded(preflight: report) }
    }

    private func pullChosenModelIfNeeded(preflight: MacPreflightReport) async {
        guard preflight.canProceed else { return }
        guard let model = MacPreflightService.automaticPullModel(
            chosenModel: preflight.chosenModel, selectedModel: config.ollamaModel
        ) else { return }
        guard detection.ollamaReachable, !detection.modelReady else { return }
        guard !modelPullInFlight else { return }
        modelPullInFlight = true
        let outcome = await OllamaService.pullModel(model) { line in
            Task { @MainActor in
                pullProgressLine = line
            }
        }
        modelPullInFlight = false
        if case .finished = outcome {
            pullProgressLine = "Download complete."
        } else if case let .failed(msg) = outcome {
            pullProgressLine = msg
        }
        await refreshDetection()
    }

    private func runAutomaticFlowIfNeeded() async {
        if detection.readyToFinish {
            await finishIfDaemonHealthy()
            return
        }
        guard detection.needsInstallBootstrap, !didRunBootstrap else { return }
        didRunBootstrap = true
        busy = true
        if config.telegramToken.isEmpty, let token = TelegramTokenStore.loadToken() {
            config.telegramToken = token
        }
        await appState.bootstrapAndStart(config: config)
        busy = false
        await refreshDetection()
        if detection.readyToFinish {
            await finishIfDaemonHealthy()
        }
    }

    private func finishIfDaemonHealthy() async {
        guard detection.readyToFinish else { return }
        await appState.runDoctor()
        if appState.hearthStatus.state == .working {
            appState.completeOnboarding()
        }
    }

    private var ollamaModelBinding: Binding<String> {
        Binding(
            get: { config.ollamaModel },
            set: {
                didEditModel = true
                config.ollamaModel = $0
            }
        )
    }

    private var repoPathBinding: Binding<String> {
        Binding(
            get: { config.repoRootURL.path },
            set: { config.repoRootURL = URL(fileURLWithPath: $0, isDirectory: true) }
        )
    }
}
