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
        XCTAssertFalse(HearthNbCutoverStore.isEnabled(defaults: defaults))
        XCTAssertFalse(HearthEngineStore.engineToggleAvailable(defaults: defaults))
    }

    func testEffectiveKindLockedToLegacyWhenCutoverOff() {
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

    func testRollbackStopsAndUnloadsNbWhenCutoverOff() throws {
        defaults.set(false, forKey: HearthNbCutoverStore.userDefaultsKey)
        defaults.set(HearthEngineKind.nb.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        let label = HearthEngineConfig.nbLaunchAgentLabel
        let service = "gui/\(getuid())/\(label)"
        let plist = home.appendingPathComponent("Library/LaunchAgents/\(label).plist")
        try Data("plist".utf8).write(to: plist)
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-nb-launch"
        DaemonManager.launchctlRunner = fake

        try DaemonManager.shared.rollbackNbEngineIfCutoverOff()

        XCTAssertFalse(FileManager.default.fileExists(atPath: plist.path))
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", service] })
        XCTAssertTrue(fake.calls.contains { $0.1 == ["disable", service] })
        XCTAssertFalse(fake.calls.contains { $0.1.first == "bootstrap" })
    }

    func testRollbackDoesNotStopNbWhenCutoverOn() throws {
        defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        let fake = FakeLaunchctlRunner()
        DaemonManager.launchctlRunner = fake
        try DaemonManager.shared.rollbackNbEngineIfCutoverOff()
        XCTAssertTrue(fake.calls.isEmpty)
    }

    func testEnforceExclusiveEngineUnloadsPeerBeforeStart() throws {
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let service = "gui/\(getuid())/\(legacy)"
        let plist = home.appendingPathComponent("Library/LaunchAgents/\(legacy).plist")
        try Data("plist".utf8).write(to: plist)
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-daemon-launch"
        DaemonManager.launchctlRunner = fake

        try DaemonManager.shared.enforceExclusiveEngine(
            keeping: HearthEngineConfig.nbLaunchAgentLabel
        )

        XCTAssertFalse(FileManager.default.fileExists(atPath: plist.path))
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", service] })
        XCTAssertFalse(fake.calls.contains { $0.1.first == "bootstrap" })
        let nbService = "gui/\(getuid())/\(HearthEngineConfig.nbLaunchAgentLabel)"
        XCTAssertFalse(fake.calls.contains { $0.1 == ["bootout", nbService] })
    }

    func testEnforceRefusesToStartWhenPeerStaysLoaded() {
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let service = "gui/\(getuid())/\(legacy)"
        let fake = FakeLaunchctlRunner()
        fake.responses[service] = "program = /tmp/hearth-daemon-launch"
        fake.ignoreBootoutTargets.insert(service)
        DaemonManager.launchctlRunner = fake

        XCTAssertThrowsError(
            try DaemonManager.shared.enforceExclusiveEngine(
                keeping: HearthEngineConfig.nbLaunchAgentLabel
            )
        ) { error in
            XCTAssertTrue(String(describing: error).contains(legacy))
        }
    }

    func testVerifyOnlyOneEngineLoadedThrowsWhenPeerStaysLoaded() {
        let legacy = HearthEngineConfig.legacyLaunchAgentLabel
        let nb = HearthEngineConfig.nbLaunchAgentLabel
        let legacyService = "gui/\(getuid())/\(legacy)"
        let nbService = "gui/\(getuid())/\(nb)"
        let fake = FakeLaunchctlRunner()
        fake.responses[legacyService] = "program = /tmp/hearth-daemon-launch"
        fake.responses[nbService] = "program = /tmp/hearth-nb-launch"
        fake.ignoreBootoutTargets.insert(legacyService)
        DaemonManager.launchctlRunner = fake

        XCTAssertThrowsError(
            try DaemonManager.shared.verifyOnlyOneEngineLoaded(expectedLabel: nb)
        ) { error in
            XCTAssertTrue(String(describing: error).contains(legacy))
        }
    }

    func testDaemonManagerUsesInjectedLaunchctlRunner() {
        let fake = FakeLaunchctlRunner()
        fake.responses["gui/\(getuid())/com.hearth.daemon"] = "program = /tmp/hearth-daemon-launch"
        DaemonManager.launchctlRunner = fake
        defaults.set(HearthEngineKind.legacy.rawValue, forKey: HearthEngineStore.userDefaultsKey)

        let manager = DaemonManager.shared
        XCTAssertEqual(manager.activeEngineConfig().kind, .legacy)
        _ = manager.launchAgentSnapshot()
        XCTAssertFalse(fake.calls.isEmpty)
        XCTAssertEqual(fake.calls.first?.1.first, "print")
    }

    func testStopBootoutsNbWhenSelectionIsLegacyAndCutoverOn() throws {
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

        try DaemonManager.shared.unloadLaunchAgent()

        XCTAssertFalse(FileManager.default.fileExists(atPath: nbPlist.path))
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", nbService] })
        XCTAssertTrue(fake.calls.contains { $0.1 == ["disable", nbService] })
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", legacyService] })
    }

    func testLaunchCleanupStopsNbWhenSelectionIsLegacyAndCutoverOn() throws {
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

        try DaemonManager.shared.stopEnginesThatDoNotMatchSelection()

        XCTAssertFalse(FileManager.default.fileExists(atPath: nbPlist.path))
        XCTAssertTrue(fake.calls.contains { $0.1 == ["bootout", nbService] })
        XCTAssertFalse(fake.calls.contains { $0.1 == ["bootout", legacyService] })
    }
}
#endif
