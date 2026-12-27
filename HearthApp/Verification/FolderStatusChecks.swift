import Foundation

private final class MemoryDefaults: UserDefaults {
    var values: [String: Any] = [:]
    override func string(forKey key: String) -> String? { values[key] as? String }
    override func bool(forKey key: String) -> Bool { values[key] as? Bool ?? false }
    override func set(_ value: Any?, forKey key: String) { values[key] = value }
    override func set(_ value: Bool, forKey key: String) { values[key] = value }
}

@main @MainActor
struct FolderStatusChecks {
    static func main() async throws {
        let labels = try JSONDecoder().decode([String: String].self, from: FileHandle.standardInput.readDataToEndOfFile())
        precondition(Set(labels.keys) == ["selected", "legacy", "skip", "denied", "cancel", "missing"])
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        let fm = FileManager.default
        let cacheKey = "hearth.firstLaunch.folder"
        for (scenario, label) in labels.sorted(by: { $0.key < $1.key }) {
            let support = root.appendingPathComponent(scenario)
            let folder = support.appendingPathComponent("Orchard")
            if scenario != "missing" { try fm.createDirectory(at: folder, withIntermediateDirectories: true) }
            let defaults = MemoryDefaults()
            defaults.set(true, forKey: FirstLaunch.flag)
            let flow = FirstLaunchFlow(defaults: defaults)
            precondition(FirstLaunch.isActive(in: defaults))
            await flow.prepare { _ in .ready("fixture") }
            flow.showConnections()
            flow.begin([.files])
            var picks = 0
            await flow.resolveCurrent(connect: scenario != "skip") { source, request in
                precondition(source == .files && request)
                picks += 1
                if scenario == "denied" { return .denied }
                if scenario == "cancel" { return .skipped }
                guard fm.fileExists(atPath: folder.path) else { return .failed }
                defaults.set(folder.path, forKey: cacheKey)
                return scenario == "legacy" ? .connected : .pending
            }
            precondition(picks == (scenario == "skip" ? 0 : 1))
            precondition(flow.statusLabel(.files) == label && flow.outcome(.files) != .connected)
            let selected = scenario == "selected" || scenario == "legacy"
            precondition(flow.folderNeedsConfirmation == selected)
            await flow.checkConnections { source, request in
                precondition(!request)
                if source == .files && scenario == "denied" { return .denied }
                return source == .calendar ? .connected : .pending
            }
            precondition(flow.statusLabel(.calendar) == "Connected" && flow.statusLabel(.files) == label)
            if scenario == "denied" {
                await flow.checkConnections { _, request in
                    precondition(!request)
                    return .pending
                }
                precondition(flow.statusLabel(.files) == "Not connected" && !flow.folderNeedsConfirmation)
            }
            if selected {
                flow.begin([.files])
                precondition(flow.current == nil)
            }
            flow.finish { defaults.set(true, forKey: OnboardingStore.completedKey) }
            precondition(!FirstLaunch.isActive(in: defaults))
            let restored = MemoryDefaults()
            restored.values = defaults.values
            let reopened = FirstLaunchFlow(defaults: restored)
            precondition(reopened.stage == .chat && reopened.outcome(.files) == .pending)
            precondition(ConnectionScopes.load(in: support).folders.isEmpty)
            precondition(!fm.fileExists(atPath: ConnectionScopes.file(in: support).path))
            print(scenario, label)
            guard scenario == "selected" else { continue }

            // No managed service. A stale success from an old adapter must not count as access.
            func checkUnverified() async {
                let passive = await FirstLaunchMac.permission(.files, request: false)
                precondition(passive == .pending)
                await reopened.checkConnections { source, request in
                    precondition(!request)
                    return source == .files ? .connected : .pending
                }
                precondition(reopened.outcome(.files) == .pending)
                precondition(reopened.statusLabel(.files) != "Connected")
                precondition(restored.string(forKey: cacheKey) == folder.path)
            }
            await checkUnverified()
            precondition(!fm.fileExists(atPath: ConnectionScopes.file(in: support).path))

            // Only the fixture's explicit managed choice writes to its scratch support directory.
            let original = ConnectionScopes.Folder(folder)!
            var managed = ConnectionScopes()
            managed.folders = [original]
            try managed.save(in: support)
            func reload() -> [ConnectionScopes.Folder] { ConnectionScopes.load(in: support).folders }
            precondition(reload() == [original] && original.available)
            let moved = support.appendingPathComponent("Moved")
            try fm.moveItem(at: folder, to: moved)
            precondition(!reload()[0].available)
            await checkUnverified()
            try fm.createDirectory(at: folder, withIntermediateDirectories: false)
            precondition(!reload()[0].available && ConnectionScopes.Folder(folder) != original)
            await checkUnverified()
            try fm.moveItem(at: folder, to: support.appendingPathComponent("Replacement"))
            try fm.moveItem(at: moved, to: folder)
            precondition(reload() == [original] && original.available)
            managed.folders = []
            try managed.save(in: support)
            await checkUnverified()
            precondition(reload().isEmpty && picks == 1)
            print("Verified unavailable service, explicit selection, move, replacement, restore and disconnect")
        }
    }
}
