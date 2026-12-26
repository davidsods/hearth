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
    @State private var pullProgressLine: String?
    @State private var modelPullInFlight = false

    private var pendingModelRestart: Bool {
        OnboardingStore.modelRestart(at: .shared, enabled: MacPreflightService.qwenEnabled) != nil
    }
    private var validatedModel: String? { try? EnvConfigStore.validatedModel(config.ollamaModel) }
    private var modelSelectionLocked: Bool {
        pendingModelRestart || (!MacPreflightService.qwenEnabled && EnvConfigStore.configuredModel(
            at: .shared, environment: ProcessInfo.processInfo.environment
        ) != nil)
    }
    private var deferredDownload: Bool {
        config.canDeferModelDownload(preflight: preflight, detection: detection)
    }
    private var currentPreflight: MacPreflightReport? {
        guard let preflight, preflight.blocksHost || preflight.chosenModel == validatedModel else { return nil }
        return preflight
    }
    private var installBlocked: Bool {
        guard let report = currentPreflight, validatedModel != nil else { return true }
        return !report.canProceed && !(report.headline == "Not enough free storage"
            && (deferredDownload || detection.modelReady))
    }
    private var canFinishSetup: Bool {
        detection.repoReady && detection.ollamaReachable && detection.telegramReady
            && (detection.modelReady || deferredDownload) && !installBlocked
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

            if let err = validatedModel == nil ? EnvConfigStoreError.invalidModel.errorDescription : appState.lastError {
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
            if canFinishSetup, !deferredDownload, !didRunBootstrap {
                didRunBootstrap = true
                await finishSetup()
            }
        }
    }

    @ViewBuilder
    private var macPreflightSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Your Mac")
                .font(.headline)
            if let preflight = currentPreflight {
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
                Text(checkingOllama ? "Checking whether this Mac can run Hearth…" : "Use Check again to verify the model.")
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
                    .disabled(busy || checkingOllama)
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
                        let pull = MacPreflightService.checkAgainRunsPreflightAndPull()
                        if pull || currentPreflight == nil {
                            await refreshOllamaSetup(pull: pull)
                        } else {
                            await refreshDetection()
                        }
                    }
                }
                .disabled(checkingOllama || busy || validatedModel == nil)
            }
            if editOllama || !detection.modelReady {
                TextField("Model name", text: ollamaModelBinding)
                    .textFieldStyle(.roundedBorder)
                    .disabled(busy || checkingOllama || modelSelectionLocked)
                    .onChange(of: config.ollamaModel) { _, _ in
                        Task { await refreshDetection() }
                    }
            }
        }
    }

    private var telegramSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            let detail = config.telegramProblem ?? (config.didEditTelegram
                ? "Ready to connect" : TelegramTokenStore.connectedStatusLine() ?? "Ready to connect")
            onboardingCheckRow(
                title: "Telegram",
                detail: detail,
                complete: detection.telegramReady,
                editAction: { editTelegram.toggle() }
            )
            // Keep the fields open while someone types. A partly typed chat ID already looks complete.
            if editTelegram || config.didEditTelegram || !detection.telegramReady {
                if config.devTestInstall {
                    Text("Paste only if you do not have a preserved token.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Text("In Telegram, message @BotFather and send /newbot to get a token. Message @userinfobot to see your chat ID.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                SecureField("BotFather token", text: telegramBinding(\.telegramToken))
                    .textFieldStyle(.roundedBorder)
                    .disabled(busy)
                TextField("Allowed chat IDs (comma-separated)", text: telegramBinding(\.allowedChatIds))
                    .textFieldStyle(.roundedBorder)
                    .disabled(busy)
                Toggle("Allow any chat (local dogfooding only)", isOn: telegramBinding(\.allowUnrestricted))
                    .disabled(busy)
            }
        }
    }

    private var installSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Ready to install")
                .font(.headline)
            if pendingModelRestart {
                Label("Model restart pending", systemImage: "arrow.clockwise")
            } else if deferredDownload {
                Label("Model download deferred until storage is available", systemImage: "internaldrive")
            } else if detection.readyToFinish {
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
            if detection.readyToFinish && !busy && !pendingModelRestart {
                Button("Finish") {
                    Task { await finishSetup() }
                }
                .keyboardShortcut(.defaultAction)
                .accessibilityLabel("Finish")
                .accessibilityIdentifier("onboarding.install.start")
            } else {
                let installTitle = busy ? "Working…" : pendingModelRestart ? "Retry restart"
                    : (detection.venvReady || deferredDownload) ? "Finish" : "Install & start"
                Button(installTitle) {
                    Task { await finishSetup() }
                }
                .keyboardShortcut(.defaultAction)
                .accessibilityLabel(installTitle)
                .accessibilityIdentifier(busy ? "onboarding.install.working" : "onboarding.install.start")
            }
        }
        .disabled(busy || checkingOllama || !canFinishSetup)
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
        config.refreshModelSelection()
        let checked = config
        let result = await OnboardingDetection.evaluate(config: checked)
        if checked.ollamaModel == config.ollamaModel, checked.repoRootURL == config.repoRootURL {
            detection = result
            // The fields may have changed while the other checks ran.
            detection.telegramReady = config.telegramProblem == nil
        }
    }

    private func refreshOllamaSetup(pull: Bool = true) async {
        guard !checkingOllama, !busy else { return }
        config.refreshModelSelection()
        guard let model = validatedModel else { return }
        checkingOllama = true
        defer { checkingOllama = false }
        pullProgressLine = nil

        let selected = MacPreflightService.retryPreflightModel(
            selectedModel: config.ollamaModel, userEdited: config.didEditModel || pendingModelRestart
        )
        var report = await MacPreflightService.evaluate(
            repoRoot: config.repoRootURL, selectedModel: selected
        )
        config.refreshModelSelection(preflight: report)
        await refreshDetection()
        if report == nil, OnboardingDetection.bundledLayoutValid(at: config.repoRootURL) {
            let detected = detection
            report = await Task.detached(priority: .utility) {
                OnboardingStore.bundledPreflight(model: model, detection: detected)
            }.value
        }
        preflight = report ?? preflight.flatMap { $0.blocksHost ? $0 : nil }
        if pull, let report { await pullChosenModelIfNeeded(preflight: report) }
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

    private func finishSetup() async {
        guard !busy, !checkingOllama else { return }
        busy = true
        defer { busy = false }
        await refreshDetection()
        guard canFinishSetup else { return }
        if config.telegramToken.isEmpty, let token = TelegramTokenStore.loadToken() {
            config.telegramToken = token
        }
        await appState.finishSetup(
            config: config, configurationReady: detection.envFileReady, deferredDownload: deferredDownload
        )
        await refreshDetection()
    }

    private var ollamaModelBinding: Binding<String> {
        Binding(
            get: { config.ollamaModel },
            set: {
                config.didEditModel = true
                config.ollamaModel = $0
            }
        )
    }

    private func telegramBinding<Value>(_ field: WritableKeyPath<OnboardingStore, Value>) -> Binding<Value> {
        Binding(
            get: { config[keyPath: field] },
            set: {
                config.didEditTelegram = true
                config[keyPath: field] = $0
                detection.telegramReady = config.telegramProblem == nil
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
