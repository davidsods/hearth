import Foundation

private struct OnboardingFixture: Decodable {
    struct Attempt: Decodable {
        let running: Bool
        let configurationReady: Bool
        let qwenEnabled: Bool?
        let installerModel: String?
        let failure: Failure?
        let installerWaitsForLock: Bool?
    }

    enum Failure: String, Decodable, Error { case write, load, stability }

    let qwenEnabled: Bool
    let ramGib: UInt64
    let ollamaFreeGib: Double
    let installed: Bool
    let savedModel: String?
    let receiptModel: String?
    let inheritedModel: String?
    let suggestedModel: String?
    let editedModel: String?
    let availableModels: [String]
    let attempts: [Attempt]
    let supportsHearth: Bool?
}

@main
struct OnboardingChecks {
    private static let modelKey = "HEARTH_OLLAMA_MODEL"

    private struct Result: Encodable {
        let wizardModel: String
        let modelReady: Bool
        let downloadDeferred: Bool
        let checkAgainPullModel: String?
        let events: [String]
        let finished: Bool
        let failure: String?
        let restart: String
        let persistedModel: String?
        let envChange: String
        let blocksHost: Bool?
    }

    @MainActor
    static func main() async throws {
        let fixture = try JSONDecoder().decode(
            OnboardingFixture.self, from: FileHandle.standardInput.readDataToEndOfFile()
        )
        let paths = HearthPaths(support: URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true))
        try FileManager.default.createDirectory(at: paths.appSupportDirectory, withIntermediateDirectories: true)
        if let savedModel = fixture.savedModel {
            try "# Preserve this comment\r\nHEARTH_LOG_LEVEL=DEBUG\r\n\(modelKey)=\(savedModel)\r\n"
                .write(to: paths.envFile, atomically: true, encoding: .utf8)
        }
        if fixture.savedModel == nil, fixture.receiptModel != nil {
            try "# Preserve this comment\r\nHEARTH_LOG_LEVEL=DEBUG\r\n"
                .write(to: paths.envFile, atomically: true, encoding: .utf8)
        }
        if let receiptModel = fixture.receiptModel {
            let receipt = InstallState(
                stateVersion: 1, repoPath: paths.appBundleURL.path, ollamaModel: receiptModel, tokenPresent: false,
                daemonLaunchagentInstalled: true, devTestInstall: false, channels: "telegram-only"
            )
            try JSONEncoder().encode(receipt).write(
                to: paths.appSupportDirectory.appendingPathComponent(InstallState.fileName)
            )
        }
        let environment = fixture.inheritedModel.map { [modelKey: $0] } ?? [:]
        var results: [Result] = []

        for (index, attempt) in fixture.attempts.enumerated() {
            if let installerModel = attempt.installerModel, attempt.installerWaitsForLock != true {
                try "# Legacy installer rollback\n\(modelKey)=\(installerModel)\n"
                    .write(to: paths.envFile, atomically: true, encoding: .utf8)
            }
            let enabled = attempt.qwenEnabled ?? fixture.qwenEnabled
            let recommendation = MacPreflightService.recommendedModel(ramGib: fixture.ramGib, qwenEnabled: enabled)
            // Create a new store on every retry to exercise recovery after the app exits.
            var config = OnboardingStore(
                repoRootURL: paths.appSupportDirectory, ollamaModel: recommendation,
                telegramToken: "", allowedChatIds: "", allowUnrestricted: false, skipTelegramForNow: true,
                skipIMessageForNow: true, imessageAllowUnrestricted: false, devTestInstall: false
            )
            config.refreshModelSelection(paths: paths, environment: environment, qwenEnabled: enabled)
            if index == 0, let editedModel = fixture.editedModel {
                config.ollamaModel = editedModel
                config.didEditModel = true
            }
            let preflightModel = index == 0 ? fixture.suggestedModel ?? config.ollamaModel : config.ollamaModel
            let report = OnboardingStore.bundledPreflight(
                model: preflightModel,
                detection: detection(fixture, modelReady: fixture.availableModels.contains(preflightModel)),
                host: .init(supportsHearth: fixture.supportsHearth ?? true, freeDiskGib: fixture.ollamaFreeGib),
                qwenEnabled: enabled, ollamaCliInstalled: true,
                qwenVolume: { .init(freeDiskGib: fixture.ollamaFreeGib) }
            )
            config.refreshModelSelection(preflight: report, paths: paths, environment: environment, qwenEnabled: enabled)
            let modelReady = await OnboardingDetection.isConfiguredModelAvailable(config) {
                fixture.availableModels.contains($0)
            }
            let deferred = config.canDeferModelDownload(
                preflight: report, detection: detection(fixture, modelReady: modelReady), enabled: enabled
            )
            let checkAgainPullModel = MacPreflightService.checkAgainRunsPreflightAndPull(qwenEnabled: enabled)
                && report.canProceed && !modelReady
                ? MacPreflightService.automaticPullModel(chosenModel: report.chosenModel, selectedModel: config.ollamaModel)
                : nil

            var lockFD: Int32 = -1
            if attempt.installerWaitsForLock == true {
                lockFD = open(paths.envFile.path + ".lock", O_CREAT | O_RDWR, 0o600)
                guard lockFD >= 0, flock(lockFD, LOCK_EX) == 0 else { throw CocoaError(.fileWriteUnknown) }
            }
            let before = try? Data(contentsOf: paths.envFile)
            let inode = fileNumber(paths.envFile)
            var events: [String] = []
            var failure: String?
            var finished = false
            do {
                finished = try await AppState.runOnboardingSetup(
                    config: config, paths: paths, environment: environment, installed: fixture.installed,
                    configurationReady: attempt.configurationReady, running: attempt.running,
                    deferredDownload: deferred, qwenEnabled: enabled,
                    bootstrap: { events.append("bootstrap") },
                    unload: {
                        let model = EnvConfigStore.statusModel(at: paths, environment: [:]) ?? "missing"
                        events.append("unload:\(phase(paths)):\(model)")
                    },
                    load: {
                        events.append("load")
                        if attempt.failure == .load { throw OnboardingFixture.Failure.load }
                    },
                    waitForStability: {
                        events.append("stability:\(phase(paths))")
                        if attempt.failure == .stability { throw OnboardingFixture.Failure.stability }
                    },
                    checkHealth: {
                        let statusEnv = DaemonManager(paths: paths).environmentForNbStatus(
                            processEnvironment: environment, envFile: paths.envFile
                        )
                        events.append("health:\(statusEnv[modelKey] ?? "missing")")
                        return .init(
                            state: modelReady ? .working : .needsAttention, summary: "Synthetic status",
                            fixAction: "none", fixLabel: "", crashLoop: false, onlyModelMissing: !modelReady
                        )
                    },
                    writeModelEnv: { data, url in
                        events.append("write:\(phase(paths))")
                        if attempt.failure == .write { throw OnboardingFixture.Failure.write }
                        try data.write(to: url, options: .atomic)
                    }
                )
            } catch let error as OnboardingFixture.Failure {
                failure = error.rawValue
            } catch EnvConfigStoreError.invalidModel {
                failure = "invalid_model"
            }

            if lockFD >= 0 { close(lockFD) }
            let persistedModel = EnvConfigStore.statusModel(at: paths, environment: [:])
            let after = try? Data(contentsOf: paths.envFile)
            var envChange = "rewritten"
            if before == after && inode == fileNumber(paths.envFile) {
                envChange = "unchanged"
            } else if let before, let persistedModel,
                      after == before + Data("\(modelKey)=\(persistedModel)\n".utf8) {
                envChange = "appended"
            }
            results.append(Result(
                wizardModel: config.ollamaModel, modelReady: modelReady, downloadDeferred: deferred,
                checkAgainPullModel: checkAgainPullModel, events: events, finished: finished, failure: failure,
                restart: phase(paths), persistedModel: persistedModel, envChange: envChange,
                blocksHost: fixture.supportsHearth.map { _ in report.blocksHost }
            ))
        }
        FileHandle.standardOutput.write(try JSONEncoder().encode(results))
    }

    private static func detection(_ fixture: OnboardingFixture, modelReady: Bool) -> OnboardingDetectionResult {
        .init(repoReady: true, ollamaReachable: true, modelReady: modelReady, telegramReady: true,
              venvReady: fixture.installed, daemonHealthy: false, envFileReady: fixture.installed)
    }

    private static func fileNumber(_ file: URL) -> NSNumber? {
        let attributes = try? FileManager.default.attributesOfItem(atPath: file.path)
        return attributes?[.systemFileNumber] as? NSNumber
    }

    private static func phase(_ paths: HearthPaths) -> String {
        switch OnboardingStore.modelRestart(at: paths, enabled: true) {
        case .prepared: return "prepared"
        case .committed: return "committed"
        case nil: return "none"
        }
    }
}
