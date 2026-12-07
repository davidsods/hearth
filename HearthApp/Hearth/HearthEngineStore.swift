import Foundation

enum HearthEngineKind: String, Equatable, CaseIterable {
    case legacy
    case nb
}

/// Product cutover gate — no UI. A missing key defaults on. The installer and
/// first launch write true so `defaults read` agrees. Explicit false stays off.
enum HearthNbCutoverStore {
    static let userDefaultsKey = "hearthNbCutoverEnabled"

    static func isEnabled(defaults: UserDefaults = .standard) -> Bool {
        if defaults.object(forKey: userDefaultsKey) == nil {
            return true
        }
        return defaults.bool(forKey: userDefaultsKey)
    }
}

/// Engine Hearth.app supervises. A missing key defaults to nb.
/// Rollback only: `defaults write com.hearth.app hearthEngine -string daemon`.
enum HearthEngineStore {
    static let userDefaultsKey = "hearthEngine"
    static let rollbackDefaultsValue = "daemon"

    static func readKind(defaults: UserDefaults = .standard) -> HearthEngineKind {
        guard let raw = defaults.string(forKey: userDefaultsKey)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased(),
              !raw.isEmpty else {
            return .nb
        }
        switch raw {
        case rollbackDefaultsValue, "legacy", "old":
            return .legacy
        case HearthEngineKind.nb.rawValue:
            return .nb
        default:
            return .nb
        }
    }

    /// Locked to the legacy daemon when cutover is explicitly off.
    static func effectiveKind(defaults: UserDefaults = .standard) -> HearthEngineKind {
        guard HearthNbCutoverStore.isEnabled(defaults: defaults) else { return .legacy }
        return readKind(defaults: defaults)
    }

    static func writeKind(_ kind: HearthEngineKind, defaults: UserDefaults = .standard) {
        switch kind {
        case .legacy:
            defaults.set(rollbackDefaultsValue, forKey: userDefaultsKey)
        case .nb:
            defaults.set(kind.rawValue, forKey: userDefaultsKey)
        }
    }

    /// Persist the factory defaults only when those keys have never been set.
    static func applyFactoryDefaultsIfNeeded(defaults: UserDefaults = .standard) {
        if defaults.object(forKey: HearthNbCutoverStore.userDefaultsKey) == nil {
            defaults.set(true, forKey: HearthNbCutoverStore.userDefaultsKey)
        }
        if defaults.object(forKey: userDefaultsKey) == nil {
            defaults.set(HearthEngineKind.nb.rawValue, forKey: userDefaultsKey)
        }
    }

    static func engineToggleAvailable(defaults: UserDefaults = .standard) -> Bool {
        HearthNbCutoverStore.isEnabled(defaults: defaults)
    }
}

struct HearthEngineConfig: Equatable {
    static let legacyLaunchAgentLabel = "com.hearth.daemon"
    static let nbLaunchAgentLabel = "com.hearth.nb"

    let kind: HearthEngineKind

    var launchAgentLabel: String {
        switch kind {
        case .legacy: return Self.legacyLaunchAgentLabel
        case .nb: return Self.nbLaunchAgentLabel
        }
    }

    var peerLaunchAgentLabel: String {
        switch kind {
        case .legacy: return Self.nbLaunchAgentLabel
        case .nb: return Self.legacyLaunchAgentLabel
        }
    }

    var daemonLaunchWrapperFileName: String {
        switch kind {
        case .legacy: return "hearth-daemon-launch"
        case .nb: return "hearth-nb-launch"
        }
    }

    var stderrLogFileName: String {
        switch kind {
        case .legacy: return "hearth-daemon.stderr.log"
        case .nb: return "hearth-nb.stderr.log"
        }
    }

    var stdoutLogFileName: String {
        switch kind {
        case .legacy: return "hearth-daemon.stdout.log"
        case .nb: return "hearth-nb.stdout.log"
        }
    }

    func launchAgentPlist(home: URL = FileManager.default.homeDirectoryForCurrentUser) -> URL {
        home.appendingPathComponent("Library/LaunchAgents/\(launchAgentLabel).plist")
    }

    func daemonLaunchWrapper(appSupport: URL) -> URL {
        appSupport.appendingPathComponent("bin/\(daemonLaunchWrapperFileName)", isDirectory: false)
    }

    func venvPython(appSupport: URL) -> URL {
        switch kind {
        case .legacy:
            return appSupport.appendingPathComponent("venv/bin/python")
        case .nb:
            return appSupport.appendingPathComponent("venv-nb/bin/python")
        }
    }

    var statusPythonArguments: [String] {
        switch kind {
        case .legacy:
            return ["-m", "hearth_daemon", "--status"]
        case .nb:
            return ["-m", "hearth_nb", "status"]
        }
    }

    static func current(defaults: UserDefaults = .standard) -> HearthEngineConfig {
        HearthEngineConfig(kind: HearthEngineStore.effectiveKind(defaults: defaults))
    }
}