#if os(macOS)
import XCTest
@testable import Hearth

final class HearthEngineStoreTests: XCTestCase {
    private var defaults: UserDefaults!

    override func setUp() {
        super.setUp()
        defaults = UserDefaults(suiteName: "HearthEngineStoreTests")!
        defaults.removePersistentDomain(forName: "HearthEngineStoreTests")
    }

    override func tearDown() {
        defaults.removePersistentDomain(forName: "HearthEngineStoreTests")
        defaults = nil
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
        UserDefaults.standard.set(false, forKey: HearthNbCutoverStore.userDefaultsKey)
        UserDefaults.standard.set(HearthEngineKind.nb.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        defer {
            UserDefaults.standard.removeObject(forKey: HearthNbCutoverStore.userDefaultsKey)
            UserDefaults.standard.set(HearthEngineKind.legacy.rawValue, forKey: HearthEngineStore.userDefaultsKey)
        }
        XCTAssertEqual(DaemonManager.shared.activeEngineConfig().kind, .legacy)
    }

    func testPeerUnloadSkippedWhenCutoverOff() {
        let fake = FakeLaunchctlRunner()
        DaemonManager.launchctlRunner = fake
        defer { DaemonManager.launchctlRunner = SystemLaunchctlRunner.shared }

        UserDefaults.standard.set(false, forKey: HearthNbCutoverStore.userDefaultsKey)
        defer { UserDefaults.standard.removeObject(forKey: HearthNbCutoverStore.userDefaultsKey) }

        DaemonManager.shared.unloadPeerEngineIfLoaded()
        XCTAssertTrue(fake.calls.isEmpty)
    }

    func testDaemonManagerUsesInjectedLaunchctlRunner() {
        let fake = FakeLaunchctlRunner()
        fake.responses["gui/\(getuid())/com.hearth.daemon"] = "program = /tmp/hearth-daemon-launch"
        DaemonManager.launchctlRunner = fake
        defer { DaemonManager.launchctlRunner = SystemLaunchctlRunner.shared }

        HearthEngineStore.writeKind(.legacy)
        defer { HearthEngineStore.writeKind(.legacy) }

        let manager = DaemonManager.shared
        XCTAssertTrue(manager.activeEngineConfig().kind == .legacy)
        _ = manager.launchAgentSnapshot()
        XCTAssertFalse(fake.calls.isEmpty)
        XCTAssertEqual(fake.calls.first?.1.first, "print")
    }
}
#endif