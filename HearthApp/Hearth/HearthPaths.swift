import Foundation

struct HearthPaths {
    static let shared = HearthPaths()
    static let protectedSupport = URL(fileURLWithPath: "/Library/Application Support/Hearth", isDirectory: true)

    let appSupportDirectory: URL
    let envFile: URL
    let dataDirectory: URL
    let nbDataDirectory: URL
    let logsDirectory: URL
    let venvDirectory: URL
    let venvPython: URL
    let daemonLaunchWrapper: URL
    let launchAgentPlist: URL
    let launchAgentLabel = "com.hearth.daemon"

    let appBundleURL: URL

    var usesProtectedNbRuntime: Bool {
        guard let data = try? Data(contentsOf: appSupportDirectory.appendingPathComponent("install-receipt.json")),
              let receipt = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return false }
        return receipt["protected_runtime"] as? Bool == true
    }

    init(support: URL? = nil, appBundleURL: URL = Bundle.main.bundleURL) {
        self.appBundleURL = appBundleURL
        let base = support ?? FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("Hearth", isDirectory: true)
        appSupportDirectory = base
        envFile = base.appendingPathComponent(".env")
        dataDirectory = base.appendingPathComponent("data", isDirectory: true)
        nbDataDirectory = dataDirectory.appendingPathComponent("nb", isDirectory: true)
        logsDirectory = base.appendingPathComponent("logs", isDirectory: true)
        venvDirectory = base.appendingPathComponent("venv", isDirectory: true)
        venvPython = venvDirectory.appendingPathComponent("bin/python")
        daemonLaunchWrapper = base.appendingPathComponent("bin/hearth-daemon-launch", isDirectory: false)
        launchAgentPlist = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(launchAgentLabel).plist")
    }

    func bundledNbRoot() -> URL? {
        let root = appBundleURL.appendingPathComponent("Contents/Resources/hearth-nb", isDirectory: true)
        let manifest = root.appendingPathComponent("manifest.json")
        guard FileManager.default.fileExists(atPath: manifest.path) else { return nil }
        return root
    }

    func bundledDaemonRoot() -> URL? {
        guard let resources = Bundle.main.resourceURL else { return nil }
        let root = resources.appendingPathComponent("hearth-daemon", isDirectory: true)
        let manifest = root.appendingPathComponent("manifest.json")
        guard FileManager.default.fileExists(atPath: manifest.path) else { return nil }
        return root
    }

    func defaultRepoRootFromBundle() -> URL? {
        if let bundled = bundledDaemonRoot() {
            return bundled
        }
        // HearthApp/Hearth.xcodeproj lives in HearthApp/; repo root is parent of HearthApp.
        let bundle = Bundle.main.bundleURL
        let hearthAppDir = bundle.deletingLastPathComponent()
        let repo = hearthAppDir.deletingLastPathComponent()
        let daemonSrc = repo.appendingPathComponent("src/hearth_daemon")
        if FileManager.default.fileExists(atPath: daemonSrc.path) {
            return repo
        }
        return nil
    }

    func usesBundledDaemon() -> Bool {
        bundledDaemonRoot() != nil
    }

    func ensureDirectories(includeNbData: Bool = false) throws {
        try FileManager.default.createDirectory(at: appSupportDirectory, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: dataDirectory, withIntermediateDirectories: true)
        if includeNbData {
            try FileManager.default.createDirectory(at: nbDataDirectory, withIntermediateDirectories: true)
        }
        try FileManager.default.createDirectory(at: logsDirectory, withIntermediateDirectories: true)
    }

    func ensureDirectoriesForCurrentEngine() throws {
        let config = HearthEngineConfig.current()
        let includeNb = config.kind == .nb && HearthNbCutoverStore.isEnabled()
        try ensureDirectories(includeNbData: includeNb)
    }
}
