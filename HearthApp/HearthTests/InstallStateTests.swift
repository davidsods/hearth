#if os(macOS)
import XCTest
@testable import Hearth

final class InstallStateTests: XCTestCase {
    func testDecodeInstallState() throws {
        let json = """
        {
          "state_version": 1,
          "repo_path": "/Users/test/hearth",
          "ollama_model": "llama3.2",
          "token_present": true,
          "daemon_launchagent_installed": false,
          "dev_test_install": true,
          "channels": "telegram-only"
        }
        """.data(using: .utf8)!
        let state = try JSONDecoder().decode(InstallState.self, from: json)
        XCTAssertEqual(state.stateVersion, 1)
        XCTAssertEqual(state.repoPath, "/Users/test/hearth")
        XCTAssertEqual(state.ollamaModel, "llama3.2")
        XCTAssertTrue(state.tokenPresent)
        XCTAssertFalse(state.daemonLaunchagentInstalled)
    }
}

final class OnboardingModelTests: XCTestCase {
    private let qwen = "qwen4:35b-a3b"
    private let nanbeige = "nanbeige/Nanbeige4.3-3B:q6_k"
    private let legacyModel = "hearth-nanbeige-Nanbeige4.3-3B-q6_k"
    private let modelKey = "HEARTH_OLLAMA_MODEL"

    func testQwenRecommendationRequiresFlagAnd48GiB() {
        XCTAssertEqual(MacPreflightService.recommendedModel(ramGib: 48, qwenEnabled: true), qwen)
        XCTAssertEqual(MacPreflightService.recommendedModel(ramGib: 47, qwenEnabled: true), nanbeige)
        XCTAssertEqual(MacPreflightService.recommendedModel(ramGib: 64, qwenEnabled: false), nanbeige)
    }

    func testFlagOffChecksAndPersistsTheSameConfiguredModel() async throws {
        let paths = try temporaryPaths()
        try writeReceipt(model: qwen, paths: paths)
        let environment = [modelKey: "inherited-model:8b"]
        let savedModel = "saved-model:4b"
        try "HEARTH_LOG_LEVEL=DEBUG\nexport \(modelKey)=stale-model:2b\nexport \(modelKey)=\(savedModel)\n"
            .write(to: paths.envFile, atomically: true, encoding: .utf8)

        var config = makeStore(paths)
        OnboardingDetection.applyInstallState(&config, paths: paths, environment: environment, qwenEnabled: false)
        let preferredModel = MacPreflightService.preferredOnboardingModel(
            at: paths, environment: environment, qwenEnabled: false
        )
        let preflight = MacPreflightService.resolvingModel(
            in: preflightReport(), preferredModel: preferredModel, modelVolumeFreeDiskGib: 100
        )
        let daemon = DaemonManager(paths: paths)
        let legacyStatusEnvironment = daemon.environmentByReadingEnvFile(base: environment, file: paths.envFile)
        let nbStatusEnvironment = daemon.environmentForNbStatus(
            processEnvironment: environment, envFile: paths.envFile
        )
        XCTAssertEqual(config.ollamaModel, savedModel)
        XCTAssertEqual(preflight.chosenModel, savedModel)
        XCTAssertEqual(legacyStatusEnvironment[modelKey], savedModel)
        XCTAssertEqual(nbStatusEnvironment[modelKey], savedModel)
        let modelReady = await OnboardingDetection.isConfiguredModelAvailable(config) { $0 == savedModel }
        XCTAssertTrue(modelReady)

        try EnvConfigStore(paths: paths).write(config: config)
        XCTAssertEqual(EnvConfigStore.statusModel(at: paths, environment: environment), savedModel)
    }

    func testEmptyFinalModelAssignmentPreservesModelAcrossSetupAndStatus() throws {
        let paths = try temporaryPaths()
        try writeReceipt(model: qwen, paths: paths)
        let inheritedModel = "inherited-model:8b"
        let savedModel = "saved-model:4b"
        let environment = [modelKey: inheritedModel]
        let daemon = DaemonManager(paths: paths)

        for (earlierAssignment, expected) in [("", inheritedModel), ("export \(modelKey)=\(savedModel)\n", savedModel)] {
            try "\(earlierAssignment)export \(modelKey)=\n".write(to: paths.envFile, atomically: true, encoding: .utf8)
            var config = makeStore(paths)
            OnboardingDetection.applyInstallState(&config, paths: paths, environment: environment, qwenEnabled: false)
            let preferredModel = MacPreflightService.preferredOnboardingModel(
                at: paths, environment: environment, qwenEnabled: false
            )
            let preflight = MacPreflightService.resolvingModel(
                in: preflightReport(), preferredModel: preferredModel, modelVolumeFreeDiskGib: 100
            )
            XCTAssertEqual(config.ollamaModel, expected)
            XCTAssertEqual(preflight.chosenModel, expected)
            XCTAssertEqual(daemon.environmentByReadingEnvFile(base: environment, file: paths.envFile)[modelKey], expected)
            XCTAssertEqual(daemon.environmentForNbStatus(processEnvironment: environment, envFile: paths.envFile)[modelKey],
                           expected)
        }
    }

    func testFlagOffFallsBackToLegacyDefaultsWithoutConfiguration() async throws {
        let paths = try temporaryPaths()
        var config = makeStore(paths)
        OnboardingDetection.applyInstallState(&config, paths: paths, environment: [:], qwenEnabled: false)
        XCTAssertEqual(config.ollamaModel, legacyModel)
        let bundledModelReady = await OnboardingDetection.isConfiguredModelAvailable(config) { $0 == self.legacyModel }
        XCTAssertTrue(bundledModelReady)

        let preferredModel = MacPreflightService.preferredOnboardingModel(
            at: paths, environment: [:], qwenEnabled: false
        )
        let check = MacPreflightService.resolvingModel(
            in: preflightReport(), preferredModel: preferredModel, modelVolumeFreeDiskGib: 100
        )
        // The checkout wizard applies the shared Python preflight choice before checking Ollama.
        config.ollamaModel = check.chosenModel
        XCTAssertEqual(check.chosenModel, nanbeige)
        let checkoutModelReady = await OnboardingDetection.isConfiguredModelAvailable(config) { $0 == self.nanbeige }
        XCTAssertTrue(checkoutModelReady)
    }

    func testMissingQwenCannotUseNanbeigeDownloadApproval() throws {
        let json = """
        {
            "outcome": "ready", "can_proceed": true, "chosen_model": "\(nanbeige)",
            "download_size_gib": 3.7, "headline": "This Mac is ready for Hearth", "message": "",
            "facts": {
                "cpu_arch": "arm64", "ram_gib": 64, "free_disk_gib": 8, "macos_product_version": "15",
                "ollama_cli_installed": true, "ollama_api_running": true,
                "preferred_base_model": "\(qwen)", "ollama_model_installed": false
            }
        }
        """
        let report = try JSONDecoder().decode(MacPreflightReport.self, from: Data(json.utf8))
        XCTAssertTrue(report.canProceed)
        XCTAssertEqual(report.facts.ollamaModelInstalled, false)

        let resolved = MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, modelVolumeFreeDiskGib: 8
        )
        XCTAssertEqual(resolved.chosenModel, qwen)
        XCTAssertEqual(resolved.downloadSizeGib, 36)
        XCTAssertFalse(resolved.canProceed)
        XCTAssertEqual(resolved.outcome, "cannot_run")

        XCTAssertFalse(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, modelVolumeFreeDiskGib: 36
        ).canProceed)
        XCTAssertTrue(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, modelVolumeFreeDiskGib: 37
        ).canProceed)
    }

    func testCheckoutUsesModelVolumeCapacityEvenWhenHomeHasRoom() {
        var report = preflightReport()
        report.facts.preferredBaseModel = qwen
        report.facts.ollamaModelInstalled = false
        XCTAssertEqual(report.facts.freeDiskGib, 100)

        for pythonChoice in [nanbeige, qwen] {
            report.chosenModel = pythonChoice
            let resolved = MacPreflightService.resolvingModel(
                in: report, preferredModel: qwen, modelVolumeFreeDiskGib: 8
            )
            XCTAssertEqual(resolved.chosenModel, qwen)
            XCTAssertEqual(resolved.downloadSizeGib, 36)
            XCTAssertFalse(resolved.canProceed)
            XCTAssertEqual(resolved.outcome, "cannot_run")
        }
        XCTAssertFalse(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, modelVolumeFreeDiskGib: nil
        ).canProceed)
    }

    func testOnlyInstalledSelectedModelCanSkipDownloadHeadroom() {
        var report = preflightReport()
        report.facts.ollamaModelInstalled = true
        report.facts.preferredBaseModel = nanbeige
        XCTAssertFalse(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, modelVolumeFreeDiskGib: 8
        ).canProceed)

        report.facts.preferredBaseModel = qwen
        XCTAssertTrue(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, modelVolumeFreeDiskGib: 8
        ).canProceed)
    }

    func testAutomaticPullRejectsModelsFromConfigEnvironmentAndReceipt() async throws {
        let paths = try temporaryPaths()
        let receiptModel = "registry.ollama.ai/library/\(qwen)"
        let inheritedModel = "other-model:latest"
        let savedModel = "evil.example/model:tag"
        try writeReceipt(model: receiptModel, paths: paths)
        try "\(modelKey)=\(savedModel)\n".write(to: paths.envFile, atomically: true, encoding: .utf8)
        var config = makeStore(paths)
        let environment = [modelKey: inheritedModel]

        for (model, env) in [(savedModel, environment), (inheritedModel, environment), (receiptModel, [:])] {
            OnboardingDetection.applyInstallState(&config, paths: paths, environment: env, qwenEnabled: false)
            XCTAssertEqual(config.ollamaModel, model)
            await assertPullRejected(config.ollamaModel)
            if model == savedModel { try FileManager.default.removeItem(at: paths.envFile) }
        }
        for model in ["", "--insecure", "llama3.2:1b", "\(qwen)\n\(nanbeige)", "evil.example/\(nanbeige)"] {
            await assertPullRejected(model)
        }
    }

    func testAutomaticPullRunsBothApprovedModelsThroughLocalOllama() async throws {
        let paths = try temporaryPaths()
        let cli = paths.appSupportDirectory.appendingPathComponent("ollama")
        for model in [qwen, nanbeige] {
            let script = """
            #!/bin/sh
            [ "$OLLAMA_HOST" = "http://127.0.0.1:11434" ] &&
              [ "$#" = 3 ] && [ "$1" = "pull" ] && [ "$2" = "--" ] && [ "$3" = "\(model)" ]
            """
            try script.write(to: cli, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: cli.path)
            let result = await OllamaService.pullModel(model, findExecutable: { cli.path }) { _ in }
            XCTAssertEqual(result, .finished)
        }
    }

    private func assertPullRejected(_ model: String) async {
        let result = await OllamaService.pullModel(model, findExecutable: {
            XCTFail("Ollama lookup attempted for \(model.debugDescription)")
            return nil
        }) { _ in }
        XCTAssertEqual(result, .failed("Download this model manually in Ollama, then check again."))
    }

    private func temporaryPaths() throws -> HearthPaths {
        let support = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        addTeardownBlock { try FileManager.default.removeItem(at: support) }
        return HearthPaths(support: support, appBundleURL: support.appendingPathComponent("Hearth.app"))
    }

    private func makeStore(_ paths: HearthPaths) -> OnboardingStore {
        OnboardingStore(
            repoRootURL: paths.appBundleURL, ollamaModel: legacyModel, telegramToken: "", allowedChatIds: "",
            allowUnrestricted: false, skipTelegramForNow: true, skipIMessageForNow: true,
            imessageAllowUnrestricted: false, devTestInstall: false
        )
    }

    private func writeReceipt(model: String, paths: HearthPaths) throws {
        let state = InstallState(
            stateVersion: 1, repoPath: paths.appBundleURL.path, ollamaModel: model, tokenPresent: false,
            daemonLaunchagentInstalled: true, devTestInstall: false, channels: "telegram-only"
        )
        try JSONEncoder().encode(state).write(to: paths.appSupportDirectory.appendingPathComponent(InstallState.fileName))
    }

    private func preflightReport() -> MacPreflightReport {
        MacPreflightReport(
            outcome: "ready", canProceed: true, chosenModel: nanbeige, downloadSizeGib: 3.7,
            headline: "This Mac is ready for Hearth", message: "", fixHint: nil,
            facts: .init(cpuArch: "arm64", ramGib: 64, freeDiskGib: 100, macosProductVersion: "15",
                         ollamaCliInstalled: true, ollamaApiRunning: true)
        )
    }
}
#endif
