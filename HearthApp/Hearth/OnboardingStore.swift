import Foundation

struct OnboardingStore {
    static let completedKey = "hearth.onboarding.completed"
    static let devTestInstallKey = "hearth.devTestInstall"
    var repoRootURL: URL
    var ollamaModel: String
    var telegramToken: String
    var allowedChatIds: String
    var allowUnrestricted: Bool
    var skipTelegramForNow: Bool
    var skipIMessageForNow: Bool
    var imessageAllowUnrestricted: Bool

    var devTestInstall: Bool
    var didEditModel = false
    var didEditTelegram = false

    var trimmedTelegramToken: String { telegramToken.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var chatIDEntries: [String] {
        allowedChatIds.split(separator: ",").map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
    }
    /// The comma-separated form the daemon reads.
    var normalizedChatIDs: String { chatIDEntries.joined(separator: ",") }

    /// What still has to be entered before Telegram can answer, or nil when it is ready.
    var telegramProblem: String? {
        if trimmedTelegramToken.isEmpty { return "Paste the bot token from @BotFather in Telegram." }
        guard trimmedTelegramToken.range(of: #"^[0-9]+:[A-Za-z0-9_-]+$"#, options: .regularExpression) != nil else {
            return "That doesn’t look like a bot token. It has numbers, a colon, then letters and numbers."
        }
        guard chatIDEntries.allSatisfy({ Int64($0) != nil }) else {
            return "Chat IDs are numbers, separated by commas."
        }
        // The daemon ignores every chat that is not listed.
        if chatIDEntries.isEmpty, !allowUnrestricted {
            return "Add your chat ID so Hearth answers you and nobody else."
        }
        return nil
    }

    /// Show the access rules already saved, so finishing setup again does not clear them.
    mutating func loadSavedTelegramAccess(at paths: HearthPaths) {
        let saved = EnvConfigStore.statusEnvironment(base: [:], file: paths.envFile)
        if let ids = saved["HEARTH_TELEGRAM_ALLOWED_CHAT_IDS"] { allowedChatIds = ids }
        if let open = saved["HEARTH_TELEGRAM_ALLOW_UNRESTRICTED"] {
            allowUnrestricted = ["true", "1", "yes", "on"].contains(open.lowercased())
        }
    }

    static func modelRestartMarker(at paths: HearthPaths) -> URL {
        paths.appSupportDirectory.appendingPathComponent("pending-onboarding-model-restart")
    }

    enum ModelRestart: Equatable {
        case prepared(String), committed
    }

    private struct RestartIntent: Codable {
        let model: String
        let originalEnv: EnvRevision
    }

    private struct EnvRevision: Codable, Equatable {
        let inode: UInt64
        let modified: Date

        static func read(_ url: URL) throws -> Self {
            let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
            guard let inode = attributes[.systemFileNumber] as? NSNumber,
                  let modified = attributes[.modificationDate] as? Date else { throw CocoaError(.fileReadUnknown) }
            return Self(inode: inode.uint64Value, modified: modified)
        }
    }

    static func modelRestart(at paths: HearthPaths, enabled: Bool) -> ModelRestart? {
        let marker = modelRestartMarker(at: paths)
        guard FileManager.default.fileExists(atPath: marker.path) else { return nil }
        if let data = try? Data(contentsOf: marker),
           let intent = try? JSONDecoder().decode(RestartIntent.self, from: data),
           (try? EnvRevision.read(paths.envFile)) == intent.originalEnv {
            return enabled ? .prepared(intent.model) : nil
        }
        // A replacement (including an installer rollback) owns the model once .env changes.
        return .committed
    }

    static func replaceModel(_ selection: String, at paths: HearthPaths, write: (Data, URL) throws -> Void) throws {
        // Share this lock with the legacy installer so a rollback cannot land between the revision check and replacement.
        let lock = open(paths.envFile.path + ".lock", O_CREAT | O_RDWR, 0o600)
        guard lock >= 0, flock(lock, LOCK_EX) == 0 else { throw CocoaError(.fileWriteUnknown) }
        defer { close(lock) }
        let model = try EnvConfigStore.validatedModel(selection)
        let originalEnv = try EnvRevision.read(paths.envFile)
        guard modelRestart(at: paths, enabled: true) != .committed else { throw CocoaError(.fileWriteUnknown) }
        var contents = try Data(contentsOf: paths.envFile)
        let intent = RestartIntent(model: model, originalEnv: originalEnv)
        try JSONEncoder().encode(intent).write(to: modelRestartMarker(at: paths), options: .atomic)
        guard try EnvRevision.read(paths.envFile) == originalEnv else { throw CocoaError(.fileWriteUnknown) }
        if let last = contents.last, last != 10 { contents.append(10) }
        contents.append(contentsOf: "HEARTH_OLLAMA_MODEL=\(model)\n".utf8)
        try write(contents, paths.envFile)
    }

    mutating func refreshModelSelection(
        preflight: MacPreflightReport? = nil,
        paths: HearthPaths = .shared, environment: [String: String] = ProcessInfo.processInfo.environment,
        qwenEnabled: Bool = MacPreflightService.qwenEnabled
    ) {
        switch Self.modelRestart(at: paths, enabled: qwenEnabled) {
        case .prepared(let model): ollamaModel = model
        case .committed: ollamaModel = EnvConfigStore.statusModel(at: paths, environment: [:]) ?? ""
        case nil:
            if (!didEditModel || !qwenEnabled),
               let configured = EnvConfigStore.configuredModel(at: paths, environment: environment) {
                ollamaModel = configured
            } else if !didEditModel, let preflight, preflight.canProceed,
                      let selected = try? EnvConfigStore.validatedModel(preflight.chosenModel) {
                ollamaModel = selected
            }
        }
    }

    func canDeferModelDownload(
        preflight: MacPreflightReport?, detection: OnboardingDetectionResult,
        enabled: Bool = MacPreflightService.qwenEnabled
    ) -> Bool {
        enabled && detection.ollamaReachable && !detection.modelReady
            && preflight?.canProceed == false && preflight?.headline == "Not enough free storage"
            && preflight?.chosenModel == EnvConfigStore.normalizedModel(ollamaModel)
    }

    static func bundledPreflight(
        model: String, detection: OnboardingDetectionResult, host: BundledPreflightReport? = nil,
        qwenEnabled: Bool = MacPreflightService.qwenEnabled,
        ollamaCliInstalled: Bool = OllamaService.ollamaExecutable() != nil,
        qwenVolume: () -> OllamaModelVolume? = { MacPreflightService.qwenModelVolume() }
    ) -> MacPreflightReport {
        let host = host ?? MacPreflightService.evaluate(model: model, qwenEnabled: qwenEnabled)
        let report = MacPreflightReport(
            outcome: host.supportsHearth ? "ready" : "cannot_run", canProceed: host.supportsHearth,
            chosenModel: model, downloadSizeGib: host.downloadSizeGib ?? 0,
            headline: host.supportsHearth ? "This Mac can run Hearth" : "Hearth requires Apple silicon",
            message: "Hearth is set up to use \(model).", fixHint: nil,
            facts: .init(
                cpuArch: host.supportsHearth ? "arm64" : "x86_64",
                ramGib: Int(ProcessInfo.processInfo.physicalMemory >> 30), freeDiskGib: host.freeDiskGib ?? 0,
                macosProductVersion: ProcessInfo.processInfo.operatingSystemVersionString,
                ollamaCliInstalled: ollamaCliInstalled,
                ollamaApiRunning: detection.ollamaReachable,
                preferredBaseModel: model, ollamaModelInstalled: detection.modelReady
            )
        )
        return MacPreflightService.resolvingModel(
            in: report, preferredModel: model, qwenEnabled: qwenEnabled,
            legacyFreeDiskGib: { host.freeDiskGib }, qwenVolume: qwenVolume
        )
    }

    static func initial() -> OnboardingStore {
        let defaults = UserDefaults.standard
        let devTest = defaults.bool(forKey: devTestInstallKey)
        let defaultRepo = HearthPaths.shared.defaultRepoRootFromBundle()
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("hearth")
        var store = OnboardingStore(
            repoRootURL: defaultRepo,
            ollamaModel: "hearth-nanbeige-Nanbeige4.3-3B-q6_k",
            telegramToken: "",
            allowedChatIds: "",
            allowUnrestricted: devTest,
            skipTelegramForNow: false,
            skipIMessageForNow: devTest,
            imessageAllowUnrestricted: true,
            devTestInstall: devTest
        )
        store.loadSavedTelegramAccess(at: .shared)
        OnboardingDetection.applyInstallState(&store)
        if store.telegramToken.isEmpty, let token = TelegramTokenStore.loadToken() {
            store.telegramToken = token
            store.skipTelegramForNow = false
        }
        return store
    }
}