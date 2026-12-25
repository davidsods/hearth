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
            in: preflightReport(), preferredModel: preferredModel, qwenEnabled: false, legacyFreeDiskGib: { 100 }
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
                in: preflightReport(), preferredModel: preferredModel, qwenEnabled: false, legacyFreeDiskGib: { 100 }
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
            in: preflightReport(), preferredModel: preferredModel, qwenEnabled: false, legacyFreeDiskGib: { 100 }
        )
        // The checkout wizard applies the shared Python preflight choice before checking Ollama.
        config.ollamaModel = check.chosenModel
        XCTAssertEqual(check.chosenModel, nanbeige)
        let checkoutModelReady = await OnboardingDetection.isConfiguredModelAvailable(config) { $0 == self.nanbeige }
        XCTAssertTrue(checkoutModelReady)
    }

    func testFlagOffKeepsLegacyPreflightAndPullForExplicitQwen() async throws {
        let paths = try temporaryPaths()
        let environment = [modelKey: qwen, "OLLAMA_MODELS": paths.appSupportDirectory.path]
        let preferred = MacPreflightService.preferredOnboardingModel(
            at: paths, environment: environment, qwenEnabled: false
        )
        XCTAssertEqual(preferred, qwen)
        var report = preflightReport()
        let lowSpace = MacPreflightService.resolvingModel(
            in: report, preferredModel: preferred, qwenEnabled: false, legacyFreeDiskGib: { 8 },
            qwenVolume: {
                XCTFail("Unexpected server-volume probe")
                return .init(freeDiskGib: 100)
            }
        )
        XCTAssertFalse(lowSpace.canProceed)
        XCTAssertEqual(lowSpace.headline, "Not enough free storage")
        XCTAssertEqual(lowSpace.message, "Downloading \(qwen) requires about 37 GiB of free storage on the Ollama model volume.")

        report.canProceed = false
        report.outcome = "cannot_run"
        report.chosenModel = qwen
        report.downloadSizeGib = 36
        report.headline = "Not enough free storage"
        let blocked = MacPreflightService.resolvingModel(
            in: report, preferredModel: preferred, qwenEnabled: false, legacyFreeDiskGib: { 100 }
        )
        XCTAssertEqual(blocked, report)

        XCTAssertNotNil(MacPreflightService.evaluate(model: qwen, qwenEnabled: false, environment: environment).freeDiskGib)
        XCTAssertNil(MacPreflightService.evaluate(model: qwen, qwenEnabled: true, environment: environment).freeDiskGib)
        let result = await OllamaService.pullModel(
            qwen, findExecutable: { "/usr/bin/true" }, qwenEnabled: false,
            qwenVolume: {
                XCTFail("Unexpected server-volume probe")
                return nil
            }
        ) { _ in }
        XCTAssertEqual(result, .finished)
    }

    func testNonQwenKeepsLegacyStorageErrorWithFlagOn() {
        let resolved = MacPreflightService.resolvingModel(
            in: preflightReport(), preferredModel: nanbeige, qwenEnabled: true, legacyFreeDiskGib: { nil },
            qwenVolume: {
                XCTFail("Unexpected server-volume probe")
                return nil
            }
        )
        XCTAssertFalse(resolved.canProceed)
        XCTAssertEqual(resolved.headline, "Could not verify free storage")
        XCTAssertEqual(resolved.message, "Downloading \(nanbeige) requires about 5 GiB of free storage on the Ollama model volume.")
        XCTAssertEqual(resolved.fixHint, "Check available space in the Ollama model directory, then try setup again.")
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
            in: report, preferredModel: qwen, qwenEnabled: true, legacyFreeDiskGib: { nil }, qwenVolume: { .init(freeDiskGib: 8) }
        )
        XCTAssertEqual(resolved.chosenModel, qwen)
        XCTAssertEqual(resolved.downloadSizeGib, 36)
        XCTAssertFalse(resolved.canProceed)
        XCTAssertEqual(resolved.outcome, "cannot_run")

        XCTAssertFalse(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, qwenEnabled: true, legacyFreeDiskGib: { nil }, qwenVolume: { .init(freeDiskGib: 36) }
        ).canProceed)
        XCTAssertTrue(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, qwenEnabled: true, legacyFreeDiskGib: { nil }, qwenVolume: { .init(freeDiskGib: 37) }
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
                in: report, preferredModel: qwen, qwenEnabled: true, legacyFreeDiskGib: { nil }, qwenVolume: { .init(freeDiskGib: 8) }
            )
            XCTAssertEqual(resolved.chosenModel, qwen)
            XCTAssertEqual(resolved.downloadSizeGib, 36)
            XCTAssertFalse(resolved.canProceed)
            XCTAssertEqual(resolved.outcome, "cannot_run")
        }
        XCTAssertFalse(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, qwenEnabled: true, legacyFreeDiskGib: { 100 }, qwenVolume: { nil }
        ).canProceed)
    }

    func testQwenPreflightAndAutomaticPullUseTheServerVolume() async throws {
        // The feature dataset uses the JSON subset of YAML so XCTest can run the same fixtures.
        let repo = URL(fileURLWithPath: #filePath).resolvingSymlinksInPath()
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let datasetURL = repo.appendingPathComponent("evals/features/hea514-ollama-models-volume-preflight.yaml")
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let dataset = try decoder.decode(VolumeDataset.self, from: Data(contentsOf: datasetURL))
        XCTAssertFalse(dataset.cases.isEmpty)

        for testCase in dataset.cases {
            let fixture = testCase.metadata.preflightFixture
            let args = processArguments(environment: fixture.serverEnvironment)
            let volume = MacPreflightService.qwenModelVolume(readServerArguments: { args }) { directory in
                XCTAssertEqual(directory.path, fixture.expectedDirectory, testCase.name)
                let measured = fixture.volumes[directory.path]
                XCTAssertNotNil(measured, testCase.name)
                return .init(name: measured?.name, freeDiskGib: measured?.freeGib)
            }

            var report = preflightReport()
            report.facts.freeDiskGib = fixture.homeFreeGib
            report.facts.preferredBaseModel = qwen
            report.facts.ollamaModelInstalled = false
            if fixture.homeFreeGib < 1.8 {
                report.canProceed = false
                report.outcome = "cannot_run"
                report.headline = "Not enough free storage"
            }
            let resolved = MacPreflightService.resolvingModel(
                in: report, preferredModel: qwen, qwenEnabled: true,
                legacyFreeDiskGib: { fixture.homeFreeGib }, qwenVolume: { volume }
            )
            XCTAssertEqual(resolved.canProceed, fixture.canProceed, testCase.name)
            if let headline = fixture.headline {
                XCTAssertEqual(resolved.headline, headline, testCase.name)
            }
            if let name = fixture.volumeName {
                XCTAssertTrue(resolved.message.contains(name), testCase.name)
            }

            let paths = try temporaryPaths()
            let cli = paths.appSupportDirectory.appendingPathComponent("ollama")
            let marker = paths.appSupportDirectory.appendingPathComponent("ollama.started")
            try "#!/bin/sh\ntouch \"$0.started\"\n".write(to: cli, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: cli.path)
            let result = await OllamaService.pullModel(
                qwen, findExecutable: { cli.path }, qwenEnabled: true, qwenVolume: { volume }
            ) { _ in }
            XCTAssertEqual(result, fixture.canProceed ? .finished : .failed(resolved.message), testCase.name)
            XCTAssertEqual(FileManager.default.fileExists(atPath: marker.path), fixture.canProceed, testCase.name)
        }
    }

    func testUnverifiableOllamaEnvironmentNeverProbesHearthHome() {
        for environment in [[], ["OLLAMA_MODELS=relative/models", "HOME=/Users/fixture"]] {
            let args = processArguments(environment: environment)
            XCTAssertNil(MacPreflightService.qwenModelVolume(readServerArguments: { args }) { _ in
                XCTFail("The model directory could not be verified")
                return .init(freeDiskGib: 100)
            })
        }
    }

    func testOllamaListenerMatchingUsesThePullEndpoint() {
        let fields = "p123\nn192.0.2.50:11434\np456\nn127.0.0.1:11434\n"
        XCTAssertEqual(MacPreflightService.ollamaListenerPID(in: fields), 456)
        XCTAssertEqual(MacPreflightService.ollamaListenerPID(in: "p123\nn*:11434\n"), 123)
        XCTAssertNil(MacPreflightService.ollamaListenerPID(in: fields + "p789\nn*:11434\n"))
        XCTAssertNil(MacPreflightService.ollamaListenerPID(in: "p123\nn192.0.2.50:11434\n"))
    }

    func testModelVolumeProbeDoesNotWalkPastADanglingSymlink() throws {
        let paths = try temporaryPaths()
        let directory = paths.appSupportDirectory
        let models = directory.appendingPathComponent("models")
        try FileManager.default.createSymbolicLink(at: models, withDestinationURL: directory.appendingPathComponent("missing"))
        XCTAssertNil(MacPreflightService.measureModelVolume(at: models.appendingPathComponent("blobs")).freeDiskGib)
    }

    func testUnavailableMountKeepsConfiguredVolumeName() {
        let name = "Fixture SSD \(UUID().uuidString)"
        let args = processArguments(environment: ["OLLAMA_MODELS=/Volumes/\(name)/models"])
        let volume = MacPreflightService.qwenModelVolume(readServerArguments: { args })
        XCTAssertNil(volume?.freeDiskGib)
        XCTAssertEqual(volume?.name, name)
    }

    func testMountedModelDirectoryCanStoreBlobsOnStartupVolume() throws {
        let paths = try temporaryPaths()
        let root = paths.appSupportDirectory.resolvingSymlinksInPath()
        let volumes = root.appendingPathComponent("Volumes", isDirectory: true)
        let mount = volumes.appendingPathComponent("Fixture SSD", isDirectory: true)
        let models = mount.appendingPathComponent("models", isDirectory: true)
        let blobs = models.appendingPathComponent("blobs", isDirectory: true)
        let target = root.appendingPathComponent("local-blobs", isDirectory: true)
        let files = FileManager.default
        try files.createDirectory(at: models, withIntermediateDirectories: true)
        try files.createDirectory(at: target, withIntermediateDirectories: true)
        try files.createSymbolicLink(at: blobs, withDestinationURL: target)
        let startupVolume = try XCTUnwrap(target.resourceValues(forKeys: [.volumeURLKey]).volume)

        let mounted = MacPreflightService.measureModelVolume(at: blobs, volumes: volumes) { directory in
            if directory.path == mount.path { return mount }
            XCTAssertEqual(directory.resolvingSymlinksInPath().path, target.path)
            return startupVolume
        }
        XCTAssertNotNil(mounted.freeDiskGib)
        XCTAssertEqual(mounted.name, try target.resourceValues(forKeys: [.volumeNameKey]).volumeName)

        let unmounted = MacPreflightService.measureModelVolume(at: blobs, volumes: volumes)
        XCTAssertNil(unmounted.freeDiskGib)
        XCTAssertEqual(unmounted.name, mount.lastPathComponent)
    }

    private struct VolumeDataset: Decodable {
        struct Case: Decodable {
            struct Metadata: Decodable {
                struct Fixture: Decodable {
                    struct Volume: Decodable {
                        let name: String
                        let freeGib: Double?
                    }
                    let homeFreeGib: Double
                    let serverEnvironment: [String]
                    let volumes: [String: Volume]
                    let expectedDirectory: String
                    let canProceed: Bool
                    let headline: String?
                    let volumeName: String?
                }
                let preflightFixture: Fixture
            }
            let name: String
            let metadata: Metadata
        }
        let cases: [Case]
    }

    private func processArguments(environment: [String]) -> Data {
        var argumentCount: Int32 = 2
        var data = withUnsafeBytes(of: &argumentCount) { Data($0) }
        let fields = ["/fixture/bin/ollama", "", "", "ollama", "serve"] + environment + [""]
        data.append(contentsOf: (fields.joined(separator: "\0") + "\0").utf8)
        return data
    }

    func testOnlyInstalledSelectedModelCanSkipDownloadHeadroom() {
        var report = preflightReport()
        report.facts.ollamaModelInstalled = true
        report.facts.preferredBaseModel = nanbeige
        XCTAssertFalse(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, qwenEnabled: true, legacyFreeDiskGib: { nil }, qwenVolume: { .init(freeDiskGib: 8) }
        ).canProceed)

        report.facts.preferredBaseModel = qwen
        XCTAssertTrue(MacPreflightService.resolvingModel(
            in: report, preferredModel: qwen, qwenEnabled: true, legacyFreeDiskGib: { nil }, qwenVolume: { .init(freeDiskGib: 8) }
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
            let result = await OllamaService.pullModel(
                model, findExecutable: { cli.path }, qwenEnabled: true, qwenVolume: { .init(freeDiskGib: 37) }
            ) { _ in }
            XCTAssertEqual(result, .finished)
        }
    }


    func testCheckAgainRetriesPreflightAndPullOnlyWhenQwenFlagIsOn() throws {
        XCTAssertTrue(MacPreflightService.checkAgainRunsPreflightAndPull(qwenEnabled: true))
        XCTAssertFalse(MacPreflightService.checkAgainRunsPreflightAndPull(qwenEnabled: false))

        let onboarding = try source("HearthApp/Hearth/OnboardingView.swift")
        let button = try XCTUnwrap(onboarding.range(of: "Button(\"Check again\")"))
        let action = String(onboarding[button.lowerBound...].prefix(420))
        XCTAssertTrue(action.contains("MacPreflightService.checkAgainRunsPreflightAndPull()"))
        XCTAssertTrue(action.contains("await refreshOllamaSetup()"))
        XCTAssertTrue(action.contains("await refreshDetection()"))
        let flagOff = try XCTUnwrap(action.range(of: "} else {"))
        XCTAssertTrue(action[flagOff.upperBound...].contains("await refreshDetection()"))
        XCTAssertFalse(action[flagOff.upperBound...].contains("refreshOllamaSetup"))
    }

    func testRetryPreflightUsesTheNormalizedUserSelection() throws {
        XCTAssertEqual(
            MacPreflightService.retryPreflightModel(selectedModel: "  \(nanbeige)  ", userEdited: true),
            nanbeige
        )
        XCTAssertNil(MacPreflightService.retryPreflightModel(selectedModel: nanbeige, userEdited: false))
        XCTAssertNil(MacPreflightService.retryPreflightModel(selectedModel: "   ", userEdited: true))

        var report = preflightReport()
        report.chosenModel = qwen
        let selected = MacPreflightService.retryPreflightModel(selectedModel: " \(nanbeige) ", userEdited: true)
        let resolved = MacPreflightService.resolvingModel(
            in: report, preferredModel: selected, qwenEnabled: true,
            legacyFreeDiskGib: { 100 }, qwenVolume: { .init(freeDiskGib: 8) }
        )
        XCTAssertEqual(resolved.chosenModel, nanbeige)
        XCTAssertTrue(resolved.canProceed)

        let onboarding = try source("HearthApp/Hearth/OnboardingView.swift")
        XCTAssertTrue(onboarding.contains("selectedModel: config.ollamaModel, userEdited: didEditModel"))
        XCTAssertTrue(onboarding.contains("selectedModel: selected"))
        let preflight = try source("HearthApp/Hearth/MacPreflightService.swift")
        XCTAssertTrue(preflight.contains("EnvConfigStore.normalizedModel(selectedModel)"))
        XCTAssertTrue(preflight.contains("arguments += [\"--base-model\", preferredModel]"))
    }

    func testAutomaticPullUsesTheSameApprovedSelectionAsPreflight() {
        XCTAssertEqual(
            MacPreflightService.automaticPullModel(chosenModel: nanbeige, selectedModel: " \(nanbeige) "),
            nanbeige
        )
        XCTAssertEqual(
            MacPreflightService.automaticPullModel(chosenModel: qwen, selectedModel: qwen),
            qwen
        )
        XCTAssertNil(MacPreflightService.automaticPullModel(chosenModel: qwen, selectedModel: nanbeige))
        XCTAssertNil(MacPreflightService.automaticPullModel(chosenModel: "llama3.2:1b", selectedModel: "llama3.2:1b"))
        XCTAssertNil(MacPreflightService.automaticPullModel(
            chosenModel: "evil.example/\(nanbeige)", selectedModel: "evil.example/\(nanbeige)"
        ))
    }

    private func source(_ relative: String) throws -> String {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        return try String(contentsOf: root.appendingPathComponent(relative), encoding: .utf8)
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
