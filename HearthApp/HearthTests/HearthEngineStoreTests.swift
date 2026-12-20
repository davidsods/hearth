#if os(macOS)
import XCTest
@testable import Hearth

final class HearthEngineStoreTests: XCTestCase {
    private let suiteName = "HearthEngineStoreTests"
    private var defaults: UserDefaults!
    private var home: URL!

    override func setUp() {
        super.setUp()
        defaults = UserDefaults(suiteName: suiteName)!
        defaults.removePersistentDomain(forName: suiteName)
        home = FileManager.default.temporaryDirectory
            .appendingPathComponent("hearth-engine-tests-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(
            at: home.appendingPathComponent("Library/LaunchAgents", isDirectory: true),
            withIntermediateDirectories: true
        )
        DaemonManager.preferences = defaults
        DaemonManager.launchAgentHome = home
        DaemonManager.launchAgentGoneTimeout = 0
    }

    override func tearDown() {
        DaemonManager.preferences = .standard
        DaemonManager.launchAgentHome = FileManager.default.homeDirectoryForCurrentUser
        DaemonManager.launchAgentGoneTimeout = 10
        DaemonManager.launchctlRunner = SystemLaunchctlRunner.shared
        DaemonManager.statusProcessOverride = nil
        DaemonManager.stableProcessMinSecondsOverride = nil
        DaemonManager.nbDoctorProcessOverride = nil
        DaemonManager.nbDoctorTimeoutSecondsOverride = nil
        DaemonManager.resetEngineOperationConcurrencyStatsForTests()
        if let home {
            try? FileManager.default.removeItem(at: home)
        }
        defaults.removePersistentDomain(forName: suiteName)
        defaults = nil
        home = nil
        super.tearDown()
    }

    func testDefaultsToLegacyWhenUnset() {
        XCTAssertEqual(HearthEngineStore.readKind(defaults: defaults), .legacy)
        XCTAssertFalse(HearthNbCutoverStore.isEnabled(defaults: defaults))
        XCTAssertEqual(HearthEngineStore.effectiveKind(defaults: defaults), .legacy)
    }

    func testBundledReleaseUsesInfoPlistAndManifestBytes() throws {
        let app = home.appendingPathComponent("Hearth.app")
        let support = home.appendingPathComponent("Application Support")
        let bundled = app.appendingPathComponent("Contents/Resources/hearth-nb")
        try FileManager.default.createDirectory(at: bundled, withIntermediateDirectories: true)
        let info = app.appendingPathComponent("Contents/Info.plist")
        func writeBuild(_ build: String) throws {
            try PropertyListSerialization.data(
                fromPropertyList: ["CFBundleShortVersionString": "1.2.3", "CFBundleVersion": build],
                format: .binary, options: 0
            ).write(to: info)
        }
        try writeBuild("42")
        let wheel = String(repeating: "abcd1234", count: 8)
        let manifest = bundled.appendingPathComponent("manifest.json")
        let payload = "{\"hearth_nb_wheel_sha256\":\"\(wheel)\"}"
        let release = "1.2.3-42-eed9a949"
        try Data(payload.utf8).write(to: manifest)
        let pin = try DaemonManager.resolveNbRelease(app: app, support: support)
        XCTAssertEqual(pin.id, release)
        XCTAssertEqual(pin.runtime.path, support.appendingPathComponent("releases/\(release)").path)
        try Data((payload + "\n").utf8).write(to: manifest)
        XCTAssertEqual(try DaemonManager.resolveNbRelease(app: app, support: support).id, "1.2.3-42-5c65d60a")
        try writeBuild("43")
        XCTAssertEqual(try DaemonManager.resolveNbRelease(app: app, support: support).id, "1.2.3-43-5c65d60a")
    }

    func testStartupStagesMissingUpgradeBeforeReplacingSavedPin() async throws {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        HearthEngineStore.writeKind(.nb, defaults: defaults)
        let app = home.appendingPathComponent("Hearth.app")
        let support = home.appendingPathComponent("Support")
        let bundled = app.appendingPathComponent("Contents/Resources/hearth-nb")
        let scripts = bundled.appendingPathComponent("scripts")
        try FileManager.default.createDirectory(at: scripts, withIntermediateDirectories: true)
        let info = app.appendingPathComponent("Contents/Info.plist")
        let buildA = ["CFBundleShortVersionString": "1.2.3", "CFBundleVersion": "41"]
        let buildB = ["CFBundleShortVersionString": "1.2.3", "CFBundleVersion": "42"]
        func writePlist(_ value: [String: Any], to url: URL) throws {
            try PropertyListSerialization.data(fromPropertyList: value, format: .xml, options: 0).write(to: url)
        }
        try #"{"hearth_nb_wheel_sha256":"synthetic"}"#.write(
            to: bundled.appendingPathComponent("manifest.json"), atomically: true, encoding: .utf8
        )
        try writePlist(buildA, to: info)
        let old = try DaemonManager.resolveNbRelease(app: app, support: support)
        try writePlist(buildB, to: info)
        let target = try DaemonManager.resolveNbRelease(app: app, support: support)
        let stamp = target.runtime.appendingPathComponent("release.json")
        let engine = HearthEngineConfig(kind: .nb)
        let wrapper = engine.daemonLaunchWrapper(appSupport: support)
        try FileManager.default.createDirectory(at: wrapper.deletingLastPathComponent(), withIntermediateDirectories: true)
        let oldWrapper = "#!/bin/bash\n# HearthNBHost release \(old.id)\n"
        try oldWrapper.write(to: wrapper, atomically: true, encoding: .utf8)
        let plist = engine.launchAgentPlist(home: home)
        try writePlist(["EnvironmentVariables": ["HEARTH_RELEASE_ID": old.id]], to: plist)
        let oldPlist = try Data(contentsOf: plist)
        let bootstrap = scripts.appendingPathComponent("hearth-nb-bootstrap-bundled.sh")
        let daemon = DaemonManager(paths: HearthPaths(support: support, appBundleURL: app))

        try "#!/bin/bash\nexit 1\n".write(to: bootstrap, atomically: true, encoding: .utf8)
        await daemon.refreshNbReleasePinAtLaunch()
        XCTAssertFalse(FileManager.default.fileExists(atPath: stamp.path))
        XCTAssertEqual(try String(contentsOf: wrapper, encoding: .utf8), oldWrapper)
        XCTAssertEqual(try Data(contentsOf: plist), oldPlist)

        try """
        #!/bin/bash
        set -eu
        [[ "$1" == "\(bundled.path)" && "$2" == "\(support.path)" && "$3" == "\(info.path)" ]]
        mkdir -p "$2/releases/\(target.id)"
        printf '{}\\n' > "$2/releases/\(target.id)/release.json"
        """.write(to: bootstrap, atomically: true, encoding: .utf8)
        await daemon.refreshNbReleasePinAtLaunch()

        XCTAssertTrue(FileManager.default.fileExists(atPath: stamp.path))
        let launch = try String(contentsOf: wrapper, encoding: .utf8)
        XCTAssertTrue(launch.contains("export HEARTH_RELEASE_ID='\(target.id)'"))
        XCTAssertTrue(launch.contains(target.runtime.path))
        XCTAssertFalse(launch.contains(old.id))
        let updated = try XCTUnwrap(NSDictionary(contentsOf: plist)?["EnvironmentVariables"] as? [String: String])
        XCTAssertEqual(updated["HEARTH_RELEASE_ID"], target.id)
        XCTAssertEqual(updated["HEARTH_RUNTIME_DIR"], target.runtime.path)

        let host = app.appendingPathComponent("Contents/Helpers/HearthNBHost.app/Contents/MacOS/HearthNBHost")
        try FileManager.default.createDirectory(at: host.deletingLastPathComponent(), withIntermediateDirectories: true)
        try "#!/bin/bash\nprintf '%s\\n' \"$HEARTH_RELEASE_ID\"\n".write(to: host, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: host.path)
        let process = Process()
        process.executableURL = wrapper
        process.environment = ["PATH": "/usr/bin:/bin", "HOME": home.path, "HEARTH_RELEASE_ID": old.id]
        let output = Pipe()
        process.standardOutput = output
        try process.run()
        process.waitUntilExit()
        XCTAssertEqual(process.terminationStatus, 0)
        XCTAssertEqual(String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self), "\(target.id)\n")
    }

    func testRoundTripPersistence() {
        HearthEngineStore.writeKind(.nb, defaults: defaults)
        XCTAssertEqual(HearthEngineStore.readKind(defaults: defaults), .nb)
        HearthEngineStore.writeKind(.legacy, defaults: defaults)
        XCTAssertEqual(HearthEngineStore.readKind(defaults: defaults), .legacy)
    }

    func testLaunchAgentLabelsPerEngine() {
        XCTAssertEqual(
            HearthEngineConfig(kind: .legacy).launchAgentLabel,
            HearthEngineConfig.legacyLaunchAgentLabel
        )
        XCTAssertEqual(
            HearthEngineConfig(kind: .nb).launchAgentLabel,
            HearthEngineConfig.nbLaunchAgentLabel
        )
        XCTAssertEqual(
            HearthEngineConfig(kind: .legacy).peerLaunchAgentLabel,
            HearthEngineConfig.nbLaunchAgentLabel
        )
        XCTAssertEqual(
            HearthEngineConfig(kind: .nb).peerLaunchAgentLabel,
            HearthEngineConfig.legacyLaunchAgentLabel
        )
    }

    func testPlistPathsFollowLabel() {
        let home = URL(fileURLWithPath: "/Users/tester")
        let legacyPlist = HearthEngineConfig(kind: .legacy).launchAgentPlist(home: home)
        XCTAssertTrue(legacyPlist.path.hasSuffix("com.hearth.daemon.plist"))
        let nbPlist = HearthEngineConfig(kind: .nb).launchAgentPlist(home: home)
        XCTAssertTrue(nbPlist.path.hasSuffix("com.hearth.nb.plist"))
    }

    func testEngineToggleUnavailableWhenCutoverOff() {
        defaults.set(false, forKey: HearthNbCutoverStore.userDefaultsKey)
        XCTAssertFalse(HearthNbCutoverStore.isEnabled(defaults: defaults))
        XCTAssertFalse(HearthEngineStore.engineToggleAvailable(defaults: defaults))
    }

    func testEffectiveKindLockedToLegacyWhenCutoverOff() {
        defaults.set(false, forKey: HearthNbCutoverStore.userDefaultsKey)
        HearthEngineStore.writeKind(.nb, defaults: defaults)
        XCTAssertFalse(HearthNbCutoverStore.isEnabled(defaults: defaults))
        XCTAssertEqual(HearthEngineStore.effectiveKind(defaults: defaults), .legacy)
        XCTAssertEqual(HearthEngineConfig.current(defaults: defaults).kind, .legacy)
        XCTAssertEqual(
            HearthEngineConfig.current(defaults: defaults).launchAgentLabel,
            HearthEngineConfig.legacyLaunchAgentLabel
        )
    }

    func testEffectiveKindFollowsStoredKindWhenCutoverOn() {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        HearthEngineStore.writeKind(.nb, defaults: defaults)
        XCTAssertEqual(HearthEngineStore.effectiveKind(defaults: defaults), .nb)
    }

    func testDaemonManagerStaysLegacyWhenCutoverOff() {
        defaults.set(false, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.nb.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        XCTAssertEqual(DaemonManager.shared.activeEngineConfig().kind, .legacy)
    }

    func testRollbackToLegacyEngineRefusesWhenNbStaysRegistered() async {
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let service = "gui/\(getuid())/\(label)"
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-nb-launch"
        fake.ignoreBootoutTargets.insert(service)
        DaemonManager.launchctlRunner = fake

        do {
            try await DaemonManager.shared.rollbackToLegacyEngine()
            XCTFail("expected rollback to refuse while nb stays registered")
        } catch {
            XCTAssertTrue(String(describing: error).contains("still registered"))
        }
    }

    @MainActor
    func testEnsureJobGoneDoesNotBlockMainActorWhilePolling() async {
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let service = "gui/\(getuid())/\(label)"
        let plist = home.appendingPathComponent("Library/LaunchAgents/\(label).plist")
        try? Data("plist".utf8).write(to: plist)
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-nb-launch"
        fake.ignoreBootoutTargets.insert(service)
        DaemonManager.launchctlRunner = fake
        DaemonManager.launchAgentGoneTimeout = 1.0

        var mainTicks = 0
        let tickTask = Task { @MainActor in
            for _ in 0..<6 {
                try? await Task.sleep(nanoseconds: 100_000_000)
                mainTicks += 1
            }
        }
        do {
            try await DaemonManager.shared.rollbackToLegacyEngine()
            XCTFail("expected rollback to refuse while nb stays registered")
        } catch {
            XCTAssertTrue(String(describing: error).contains("still registered"))
        }
        await tickTask.value
        XCTAssertGreaterThanOrEqual(mainTicks, 4)
    }

    func testRestoreLegacyRefusesWhenNbStillRegistered() async {
        let nb = HearthEngineConfig.nbLaunchAgentLabel
        let nbService = "gui/\(getuid())/\(nb)"
        let fake = FakeLaunchctlRunner()
        fake.responses[nbService] = "program = /tmp/hearth-nb-launch"
        fake.ignoreBootoutTargets.insert(nbService)
        DaemonManager.launchctlRunner = fake

        do {
            try await DaemonManager.shared.restoreLegacyDaemonForTests(from: nil)
            XCTFail("expected restore to refuse while nb stays registered")
        } catch {
            XCTAssertTrue(String(describing: error).contains(nb))
            XCTAssertTrue(String(describing: error).contains("still registered"))
        }
    }

    func testRestoreLegacySucceedsWhenBootstrapIoErrorButLegacyIsLive() async throws {
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let service = "gui/\(getuid())/\(legacy)"
        let plist = home.appendingPathComponent("Library/LaunchAgents/\(legacy).plist")
        try Data("legacy-plist".utf8).write(to: plist)
        let fake = FakeLaunchctlRunner()
        let livePid = Int(getpid())
        fake.responses[service] = "pid = \(livePid)\nruns = 1"
        fake.bootstrapFailTargets.insert(service)
        DaemonManager.launchctlRunner = fake
        try await DaemonManager.shared.restoreLegacyDaemonForTests(from: try Data(contentsOf: plist))
    }

    func testRollbackStopsAndUnloadsNbWhenCutoverOff() async throws {
        defaults.set(false, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.nb.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let service = "gui/\(getuid())/\(label)"
        let plist = home.appendingPathComponent("Library/LaunchAgents/\(label).plist")
        try Data("plist".utf8).write(to: plist)
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-nb-launch"
        DaemonManager.launchctlRunner = fake

        try await DaemonManager.shared.rollbackNbEngineIfCutoverOff()

        XCTAssertFalse(FileManager.default.fileExists(atPath: plist.path))
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", service] })
        XCTAssertTrue(fake.calls.contains { $0.1 == ["disable", service] })
        XCTAssertFalse(fake.calls.contains { $0.1.first == "bootstrap" })
    }

    func testRollbackDoesNotStopNbWhenCutoverOn() async throws {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        let fake = FakeLaunchctlRunner()
        DaemonManager.launchctlRunner = fake
        try await DaemonManager.shared.rollbackNbEngineIfCutoverOff()
        XCTAssertTrue(fake.calls.isEmpty)
    }

    func testEnforceExclusiveEngineUnloadsPeerBeforeStart() async throws {
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let service = "gui/\(getuid())/\(legacy)"
        let plist = home.appendingPathComponent("Library/LaunchAgents/\(legacy).plist")
        try Data("plist".utf8).write(to: plist)
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-daemon-launch"
        DaemonManager.launchctlRunner = fake

        try await DaemonManager.shared.enforceExclusiveEngine(
            keeping: HearthEngineConfig.nbLaunchAgentLabel
        )

        XCTAssertFalse(FileManager.default.fileExists(atPath: plist.path))
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", service] })
        XCTAssertFalse(fake.calls.contains { $0.1.first == "bootstrap" })
        let nbService = "gui/\(getuid())/\(HearthEngineConfig.nbLaunchAgentLabel)"
        XCTAssertFalse(fake.calls.contains { $0.1 == ["bootout", nbService] })
    }

    func testEnforceRefusesToStartWhenPeerStaysLoaded() async {
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let service = "gui/\(getuid())/\(legacy)"
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-daemon-launch"
        fake.ignoreBootoutTargets.insert(service)
        DaemonManager.launchctlRunner = fake

        do {
            try await DaemonManager.shared.enforceExclusiveEngine(
                keeping: HearthEngineConfig.nbLaunchAgentLabel
            )
            XCTFail("expected enforce to refuse while peer stays loaded")
        } catch {
            XCTAssertTrue(String(describing: error).contains(legacy))
        }
    }

    func testVerifyOnlyOneEngineLoadedThrowsWhenPeerStaysLoaded() async {
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let nb = HearthEngineConfig.nbLaunchAgentLabel
        let legacyService = "gui/\(getuid())/\(legacy)"
        let nbService = "gui/\(getuid())/\(nb)"
        let fake = FakeLaunchctlRunner()
        fake.responses[legacyService] = "program = /tmp/hearth-daemon-launch"
        fake.responses[nbService] = "program = /tmp/hearth-nb-launch"
        fake.ignoreBootoutTargets.insert(legacyService)
        DaemonManager.launchctlRunner = fake

        do {
            try await DaemonManager.shared.verifyOnlyOneEngineLoaded(expectedLabel: nb)
            XCTFail("expected verify to refuse while peer stays loaded")
        } catch {
            XCTAssertTrue(String(describing: error).contains(legacy))
        }
    }

    func testDaemonManagerUsesInjectedLaunchctlRunner() async {
        let fake = FakeLaunchctlRunner()
        fake.responses["gui/\(getuid())/com.hearth.daemon"] = "program = /tmp/hearth-daemon-launch"
        DaemonManager.launchctlRunner = fake
        defaults.set(HearthEngineKind.legacy.rawValue, forKey: HearthEngineStore.userDefaultsKey)

        let manager = DaemonManager.shared
        XCTAssertEqual(manager.activeEngineConfig().kind, .legacy)
        _ = await manager.launchAgentSnapshot()
        XCTAssertFalse(fake.calls.isEmpty)
        XCTAssertEqual(fake.calls.first?.1.first, "print")
    }

    func testStopBootoutsNbWhenSelectionIsLegacyAndCutoverOn() async throws {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.legacy.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let nb = HearthEngineConfig.nbLaunchAgentLabel
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let nbService = "gui/\(getuid())/\(nb)"
        let legacyService = "gui/\(getuid())/\(legacy)"
        let nbPlist = home.appendingPathComponent("Library/LaunchAgents/\(nb).plist")
        try Data("plist".utf8).write(to: nbPlist)
        let fake = FakeLaunchctlRunner()
        fake.responses[nbService] = "program = /tmp/hearth-nb-launch"
        DaemonManager.launchctlRunner = fake

        try await DaemonManager.shared.unloadLaunchAgent()

        XCTAssertFalse(FileManager.default.fileExists(atPath: nbPlist.path))
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", nbService] })
        XCTAssertTrue(fake.calls.contains { $0.1 == ["disable", nbService] })
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", legacyService] })
        let legacyBoot = fake.calls.firstIndex { $0.1 == ["bootout", legacyService] }
        let nbBoot = fake.calls.firstIndex { $0.1 == ["bootout", nbService] }
        XCTAssertNotNil(legacyBoot)
        XCTAssertNotNil(nbBoot)
        XCTAssertLessThan(legacyBoot ?? 0, nbBoot ?? 0)
    }

    func testStopBootsOutSelectedBeforePeerCleanupThrows() async {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.legacy.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let nb = HearthEngineConfig.nbLaunchAgentLabel
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let nbService = "gui/\(getuid())/\(nb)"
        let legacyService = "gui/\(getuid())/\(legacy)"
        let nbPlist = home.appendingPathComponent("Library/LaunchAgents/\(nb).plist")
        try? Data("plist".utf8).write(to: nbPlist)
        let fake = FakeLaunchctlRunner()
        fake.responses[nbService] = "program = /tmp/hearth-nb-launch"
        fake.ignoreBootoutTargets.insert(nbService)
        DaemonManager.launchctlRunner = fake

        do {
            try await DaemonManager.shared.unloadLaunchAgent()
            XCTFail("expected unload to throw while peer cleanup fails")
        } catch { }

        let legacyBoot = fake.calls.firstIndex { $0.1 == ["bootout", legacyService] }
        let nbBoot = fake.calls.firstIndex { $0.1 == ["bootout", nbService] }
        XCTAssertNotNil(legacyBoot)
        XCTAssertNotNil(nbBoot)
        XCTAssertLessThan(legacyBoot ?? 0, nbBoot ?? 0)
    }

    func testLaunchCleanupStopsNbWhenSelectionIsLegacyAndCutoverOn() async throws {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.legacy.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let nb = HearthEngineConfig.nbLaunchAgentLabel
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let nbService = "gui/\(getuid())/\(nb)"
        let legacyService = "gui/\(getuid())/\(legacy)"
        let nbPlist = home.appendingPathComponent("Library/LaunchAgents/\(nb).plist")
        try Data("plist".utf8).write(to: nbPlist)
        let fake = FakeLaunchctlRunner()
        fake.responses[nbService] = "program = /tmp/hearth-nb-launch"
        fake.throwLabels.insert(legacy)
        DaemonManager.launchctlRunner = fake

        try await DaemonManager.shared.stopEnginesThatDoNotMatchSelection()

        XCTAssertFalse(FileManager.default.fileExists(atPath: nbPlist.path))
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", nbService] })
        XCTAssertFalse(fake.calls.contains { $0.1 == ["bootout", legacyService] })
    }

    func testNbStatusEnvUsesSelectedEngineNotDotenvLabel() throws {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.nb.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let envFile = home.appendingPathComponent("status.env")
        try [
            "PATH=/evil/bin",
            "HOME=/evil/home",
            "PYTHONPATH=/evil/py",
            "__PYVENV_LAUNCHER__=/evil/python",
            "HEARTH_LAUNCH_AGENT_LABEL=com.hearth.nb-test",
            "HEARTH_NB_TEST_DAEMON=1",
            "HEARTH_NB_PRODUCTION_TOKEN=1",
            "HEARTH_ALLOWED_TEST_BOT_IDS=999:not_a_test_bot",
            "DYLD_INSERT_LIBRARIES=/evil/lib.dylib",
            "DYLD_PRINT_LIBRARIES=1",
            "_hearth_line=evil",
            "hearth_nb_absolute_python3=/evil/python",
            "HTTPS_PROXY=http://evil-proxy",
            "SSL_CERT_FILE=/evil/ca",
            "BASH_ENV=/evil/bash",
            "PYTHONSTARTUP=/evil/startup",
            "HEARTH_OLLAMA_MODEL=llama-test",
            "",
        ].joined(separator: "\n").write(to: envFile, atomically: true, encoding: .utf8)

        let env = DaemonManager.shared.environmentForNbStatus(
            processEnvironment: [
                "PATH": "/also-evil",
                "HEARTH_LAUNCH_AGENT_LABEL": "com.hearth.nb-test",
                "HEARTH_NB_TEST_DAEMON": "1",
                "HEARTH_NB_PRODUCTION_TOKEN": "1",
                "HEARTH_ALLOWED_TEST_BOT_IDS": "222:hearth_test_davidsods_bot",
                "HEARTH_OLLAMA_MODEL": "from-process",
            ],
            envFile: envFile
        )

        XCTAssertEqual(env["HEARTH_LAUNCH_AGENT_LABEL"], HearthEngineConfig.nbLaunchAgentLabel)
        XCTAssertEqual(env["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
        XCTAssertNotEqual(env["HOME"], "/evil/home")
        XCTAssertNil(env["HEARTH_NB_TEST_DAEMON"])
        XCTAssertNil(env["HEARTH_NB_PRODUCTION_TOKEN"])
        XCTAssertNil(env["HEARTH_ALLOWED_TEST_BOT_IDS"])
        XCTAssertNil(env["PYTHONPATH"])
        XCTAssertNil(env["__PYVENV_LAUNCHER__"])
        XCTAssertNil(env["DYLD_INSERT_LIBRARIES"])
        XCTAssertNil(env["DYLD_PRINT_LIBRARIES"])
        XCTAssertNil(env["_hearth_line"])
        XCTAssertNil(env["hearth_nb_absolute_python3"])
        XCTAssertNil(env["HTTPS_PROXY"])
        XCTAssertNil(env["SSL_CERT_FILE"])
        XCTAssertNil(env["BASH_ENV"])
        XCTAssertNil(env["PYTHONSTARTUP"])
        XCTAssertEqual(env["HEARTH_OLLAMA_MODEL"], "llama-test")
    }

    func testNbStatusEnvOmitsDotenvSecretsButKeepsAllowedKeys() throws {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.nb.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let envFile = home.appendingPathComponent("secrets.env")
        try [
            "HEARTH_TELEGRAM_BOT_TOKEN=secret-bot-token",
            "HEARTH_OLLAMA_API_KEY=secret-api-key",
            "HEARTH_NB_TOKEN_FILE=/secret/path",
            "HEARTH_CUSTOM_SECRET=shh",
            "HEARTH_OLLAMA_MODEL=allowed-model",
            "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=123",
            "",
        ].joined(separator: "\n").write(to: envFile, atomically: true, encoding: .utf8)

        let env = DaemonManager.shared.environmentForNbStatus(
            processEnvironment: [
                "HEARTH_TELEGRAM_BOT_TOKEN": "from-process",
                "HEARTH_OLLAMA_API_KEY": "from-process",
            ],
            envFile: envFile
        )

        XCTAssertNil(env["HEARTH_TELEGRAM_BOT_TOKEN"])
        XCTAssertNil(env["HEARTH_OLLAMA_API_KEY"])
        XCTAssertNil(env["HEARTH_NB_TOKEN_FILE"])
        XCTAssertNil(env["HEARTH_CUSTOM_SECRET"])
        XCTAssertEqual(env["HEARTH_OLLAMA_MODEL"], "allowed-model")
        XCTAssertEqual(env["HEARTH_TELEGRAM_ALLOWED_CHAT_IDS"], "123")
    }

    func testReloadLegacyDaemonKickstartsWhenRegisteredWithoutLivePid() async throws {
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let service = "gui/\(getuid())/\(legacy)"
        let plist = home.appendingPathComponent("Library/LaunchAgents/\(legacy).plist")
        try Data("legacy-plist".utf8).write(to: plist)
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-daemon\nruns = 1"
        DaemonManager.launchctlRunner = fake

        try await DaemonManager.shared.reloadLegacyDaemonIfPresentForTests()

        XCTAssertTrue(fake.calls.contains { $0.1 == ["kickstart", "-k", service] })
        XCTAssertTrue(fake.calls.contains { $0.1.first == "bootstrap" })
    }

    func testReloadLegacyDaemonSkipsKickstartWhenLegacyIsLive() async throws {
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let service = "gui/\(getuid())/\(legacy)"
        let plist = home.appendingPathComponent("Library/LaunchAgents/\(legacy).plist")
        try Data("legacy-plist".utf8).write(to: plist)
        let fake = FakeLaunchctlRunner()
        let livePid = Int(getpid())
        fake.responses[service] = "pid = \(livePid)\nruns = 1"
        DaemonManager.launchctlRunner = fake

        try await DaemonManager.shared.reloadLegacyDaemonIfPresentForTests()

        XCTAssertFalse(fake.calls.contains { $0.1.first == "kickstart" })
        XCTAssertFalse(fake.calls.contains { $0.1.first == "bootstrap" })
    }

    func testNbStatusEnvDoesNotClaimProductionIdentityWhenCutoverOff() throws {
        defaults.set(false, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.nb.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let envFile = home.appendingPathComponent("empty.env")
        try "".write(to: envFile, atomically: true, encoding: .utf8)

        let env = DaemonManager.shared.environmentForNbStatus(
            processEnvironment: ["HEARTH_LAUNCH_AGENT_LABEL": "com.hearth.nb"],
            envFile: envFile
        )

        XCTAssertNil(env["HEARTH_LAUNCH_AGENT_LABEL"])
        XCTAssertEqual(DaemonManager.shared.activeEngineConfig().kind, .legacy)
    }

    func testStatusExitOneStillReturnsJSON() async throws {
        let script = home.appendingPathComponent("status-exit.sh")
        let summary = "Telegram bot token is not set. Paste it in the Hearth setup wizard."
        let body = """
        #!/bin/bash
        printf '%s\\n' '{"state":"needs_attention","summary":"\(summary)","fix_action":"setup_wizard","fix_label":"Open setup wizard","crash_loop":false}'
        exit 1
        """
        try body.write(to: script, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
        DaemonManager.statusProcessOverride = (executable: script.path, arguments: [])

        let output = try await DaemonManager.shared.runStatus()
        let snap = try XCTUnwrap(HearthStatusSnapshot.parse(jsonData: Data(output.utf8)))
        XCTAssertEqual(snap.state, .needsAttention)
        XCTAssertEqual(snap.summary, summary)
        XCTAssertEqual(snap.fixAction, "setup_wizard")
        XCTAssertFalse(output.contains("Daemon bootstrap failed"))
    }

    func testStatusProcessReceivesSelectedEngineLabel() async throws {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.nb.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let marker = home.appendingPathComponent("seen-label")
        let script = home.appendingPathComponent("status-label.sh")
        let body = """
        #!/bin/bash
        printf '%s' "${HEARTH_LAUNCH_AGENT_LABEL-}" > "$1"
        if [ -n "${HEARTH_NB_TEST_DAEMON+x}" ]; then printf 'set' > "$1.test"; else printf 'unset' > "$1.test"; fi
        printf '%s\\n' '{"state":"working","summary":"ok","fix_action":"none","fix_label":"","crash_loop":false}'
        """
        try body.write(to: script, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: script.path)
        DaemonManager.statusProcessOverride = (executable: script.path, arguments: [marker.path])

        let output = try await DaemonManager.shared.runStatus()
        let snap = try XCTUnwrap(HearthStatusSnapshot.parse(jsonData: Data(output.utf8)))
        XCTAssertEqual(snap.state, .working)
        let label = try String(contentsOf: marker, encoding: .utf8)
        XCTAssertEqual(label, HearthEngineConfig.nbLaunchAgentLabel)
        let testDaemon = try String(contentsOf: marker.appendingPathExtension("test"), encoding: .utf8)
        XCTAssertEqual(testDaemon, "unset")
    }

    func testIsLiveProcessRunningWhenPrintReportsCurrentPid() async {
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let service = "gui/\(getuid())/\(label)"
        let fake = FakeLaunchctlRunner()
        let pid = Int(getpid())
        fake.responses[service] = "pid = \(pid)\nruns = 1"
        DaemonManager.launchctlRunner = fake

        let live = await DaemonManager.shared.isLiveProcessRunningForTests(label: label)
        XCTAssertTrue(live)
    }

    func testIsLiveProcessRunningFalseWhenPidIsNotLive() async {
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let service = "gui/\(getuid())/\(label)"
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "pid = 1\nruns = 1"
        DaemonManager.launchctlRunner = fake

        let live = await DaemonManager.shared.isLiveProcessRunningForTests(label: label)
        XCTAssertFalse(live)
    }

    func testNbDoctorTimeoutIsTreatedAsUnhealthy() async throws {
        let paths = HearthPaths.shared
        let python = HearthEngineConfig(kind: .nb).venvPython(appSupport: paths.appSupportDirectory)
        try FileManager.default.createDirectory(
            at: python.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        let hadPython = FileManager.default.fileExists(atPath: python.path)
        if !hadPython {
            try Data("#!/bin/sh\nexit 0\n".utf8).write(to: python)
            try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: python.path)
        }
        defer {
            if !hadPython {
                try? FileManager.default.removeItem(at: python)
            }
        }
        let slow = home.appendingPathComponent("slow-doctor.sh")
        try "#!/bin/bash\nsleep 120\n".write(to: slow, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: slow.path)
        DaemonManager.nbDoctorProcessOverride = (slow.path, [])
        DaemonManager.nbDoctorTimeoutSecondsOverride = 0.15

        do {
            try await DaemonManager.shared.requireNbHealthyForTests()
            XCTFail("expected doctor timeout")
        } catch {
            XCTAssertTrue(String(describing: error).contains("health check failed"))
        }
    }

    func testEngineLoadAndUnloadSerialize() async {
        DaemonManager.resetEngineOperationConcurrencyStatsForTests()
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.legacy.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let fake = FakeLaunchctlRunner()
        fake.artificialCaptureDelayNanoseconds = 200_000_000
        DaemonManager.launchctlRunner = fake

        async let unload: Void = {
            try? await DaemonManager.shared.unloadLaunchAgent()
        }()
        async let load: Void = {
            try? await DaemonManager.shared.loadLaunchAgent()
        }()
        _ = await (unload, load)

        XCTAssertEqual(DaemonManager.engineOperationPeakConcurrentForTests, 1)
    }

    func testWaitForStableProcessSucceedsWhenPidUnchanged() async {
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let service = "gui/\(getuid())/\(label)"
        let fake = FakeLaunchctlRunner()
        let pid = Int(getpid())
        fake.responses[service] = "pid = \(pid)\nruns = 2"
        DaemonManager.launchctlRunner = fake
        DaemonManager.stableProcessMinSecondsOverride = 0.01

        do {
            try await DaemonManager.shared.waitForStableProcessForTests(label: label)
        } catch {
            XCTFail("unexpected: \(error)")
        }
    }

    @MainActor
    func testApplyEngineSelectionSurfacesRollbackFailure() async {
        defaults.set(false, forKey: HearthNbCutoverStore.userDefaultsKey)
        HearthEngineStore.writeKind(.nb, defaults: defaults)
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let service = "gui/\(getuid())/\(label)"
        let nbPlist = home.appendingPathComponent("Library/LaunchAgents/\(label).plist")
        try? Data("plist".utf8).write(to: nbPlist)
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-nb-launch"
        fake.ignoreBootoutTargets.insert(service)
        DaemonManager.launchctlRunner = fake

        let appState = AppState()
        await appState.applyEngineSelection(.legacy)

        XCTAssertNotNil(appState.lastError)
        XCTAssertTrue(appState.lastError?.contains("still registered") == true)
    }

    func testLaunchCleanupSurfacesFailureOffTheMainThread() {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.legacy.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let nb = HearthEngineConfig.nbLaunchAgentLabel
        let service = "gui/\(getuid())/\(nb)"
        let plist = home.appendingPathComponent("Library/LaunchAgents/\(nb).plist")
        try? Data("plist".utf8).write(to: plist)
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-nb-launch"
        fake.ignoreBootoutTargets.insert(service)
        DaemonManager.launchctlRunner = fake

        let surfaced = expectation(description: "cleanup failure surfaced")
        var message = ""
        DaemonManager.shared.stopUnselectedEnginesAtLaunch { text in
            message = text
            surfaced.fulfill()
        }
        wait(for: [surfaced], timeout: 2)

        XCTAssertFalse(fake.invokedOnMainThread.isEmpty)
        XCTAssertFalse(fake.invokedOnMainThread.contains(true))
        XCTAssertTrue(message.contains(nb))
    }
}
#endif
