import Darwin
import Foundation

private let modelDownloadHeadroomGib = 1.0

struct OllamaModelVolume: Sendable {
    var name: String? = nil
    let freeDiskGib: Double?
}

struct MacPreflightReport: Equatable, Decodable {
    struct Facts: Equatable, Decodable {
        var cpuArch: String
        var ramGib: Int
        var freeDiskGib: Double
        var macosProductVersion: String
        var ollamaCliInstalled: Bool
        var ollamaApiRunning: Bool
        var preferredBaseModel: String? = nil
        var ollamaModelInstalled: Bool? = nil

        enum CodingKeys: String, CodingKey {
            case cpuArch = "cpu_arch"
            case ramGib = "ram_gib"
            case freeDiskGib = "free_disk_gib"
            case macosProductVersion = "macos_product_version"
            case ollamaCliInstalled = "ollama_cli_installed"
            case ollamaApiRunning = "ollama_api_running"
            case preferredBaseModel = "preferred_base_model"
            case ollamaModelInstalled = "ollama_model_installed"
        }
    }

    var outcome: String
    var canProceed: Bool
    var chosenModel: String
    var downloadSizeGib: Double
    var headline: String
    var message: String
    var fixHint: String?
    var facts: Facts

    var blocksHost: Bool {
        !canProceed && headline != "Not enough free storage" && headline != "Could not verify free storage"
    }

    enum CodingKeys: String, CodingKey {
        case outcome
        case canProceed = "can_proceed"
        case chosenModel = "chosen_model"
        case downloadSizeGib = "download_size_gib"
        case headline
        case message
        case fixHint = "fix_hint"
        case facts
    }
}

enum MacPreflightService {
    /// Runs the shared Python preflight module from the Hearth git checkout (local facts only).
    static func evaluate(repoRoot: URL, selectedModel: String? = nil) async -> MacPreflightReport? {
        let moduleRoot = repoRoot.appendingPathComponent("src", isDirectory: true)
        let checker = moduleRoot.appendingPathComponent("hearth_daemon/mac_preflight.py")
        guard FileManager.default.fileExists(atPath: checker.path) else { return nil }

        let python = "/usr/bin/python3"
        guard FileManager.default.isExecutableFile(atPath: python) else { return nil }

        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        var env = ProcessInfo.processInfo.environment
        let qwenEnabled = Self.qwenEnabled
        let preferredModel = EnvConfigStore.normalizedModel(selectedModel)
            ?? preferredOnboardingModel(at: .shared, environment: env, qwenEnabled: qwenEnabled)
        var arguments = ["-m", "hearth_daemon.mac_preflight"]
        if let preferredModel {
            arguments += ["--base-model", preferredModel]
        }
        process.arguments = arguments
        env["PYTHONPATH"] = moduleRoot.path
        env["OLLAMA_HOST"] = "http://127.0.0.1:11434"
        process.environment = env
        process.currentDirectoryURL = moduleRoot

        let outPipe = Pipe()
        process.standardOutput = outPipe
        process.standardError = Pipe()

        return await withCheckedContinuation { continuation in
            process.terminationHandler = { [environment = env] _ in
                let data = outPipe.fileHandleForReading.readDataToEndOfFile()
                guard !data.isEmpty,
                      let report = try? JSONDecoder().decode(MacPreflightReport.self, from: data)
                else {
                    continuation.resume(returning: nil)
                    return
                }
                continuation.resume(returning: resolvingModel(
                    in: report, preferredModel: preferredModel, qwenEnabled: qwenEnabled,
                    legacyFreeDiskGib: { modelVolumeFreeDiskGib(environment: environment) }
                ))
            }
            do {
                try process.run()
            } catch {
                continuation.resume(returning: nil)
            }
        }
    }


    /// "Check again" re-runs preflight and may pull only while the Qwen onboarding flag is on.
    static func checkAgainRunsPreflightAndPull(qwenEnabled: Bool = MacPreflightService.qwenEnabled) -> Bool {
        qwenEnabled
    }

    /// A user-edited model field is the model retry should preflight. Nil keeps the configured model.
    static func retryPreflightModel(selectedModel: String, userEdited: Bool) -> String? {
        guard userEdited else { return nil }
        return EnvConfigStore.normalizedModel(selectedModel)
    }

    /// Automatic pull uses the preflight model only when it is the normalized selection
    /// and that selection is an approved built-in model.
    static func automaticPullModel(chosenModel: String, selectedModel: String) -> String? {
        guard let selected = EnvConfigStore.normalizedModel(selectedModel), chosenModel == selected else { return nil }
        guard selected == qwen || selected == nanbeige else { return nil }
        return selected
    }

    static func preferredOnboardingModel(
        at paths: HearthPaths, environment: [String: String], qwenEnabled: Bool
    ) -> String? {
        EnvConfigStore.configuredModel(at: paths, environment: environment)
            ?? (qwenEnabled ? recommendedModel(qwenEnabled: true) : nil)
    }

    static func resolvingModel(
        in report: MacPreflightReport, preferredModel: String?, qwenEnabled: Bool,
        legacyFreeDiskGib: () -> Double?, qwenVolume: () -> OllamaModelVolume? = { qwenModelVolume() }
    ) -> MacPreflightReport {
        guard let model = preferredModel else { return report }
        let modelChanged = model != report.chosenModel
        var resolved = report
        resolved.chosenModel = model
        resolved.downloadSizeGib = estimatedDownloadGib(model: model) ?? (modelChanged ? 0 : report.downloadSizeGib)
        let useServerVolume = usesServerModelVolume(for: model, qwenEnabled: qwenEnabled)
        // The checkout helper tests the home volume for its legacy model tiers.
        let legacyStorageBlockedQwen = useServerVolume && report.facts.cpuArch == "arm64"
            && report.headline == "Not enough free storage"
            && (report.facts.ramGib == 0 || report.facts.ramGib >= 4)
        guard report.canProceed || legacyStorageBlockedQwen else { return resolved }

        let modelInstalled = report.facts.preferredBaseModel == model && report.facts.ollamaModelInstalled == true
        var issue: (headline: String, message: String, hint: String)? = nil
        if !modelInstalled, resolved.downloadSizeGib > 0 {
            if useServerVolume {
                issue = storageIssue(for: model, downloadSizeGib: resolved.downloadSizeGib, volume: qwenVolume())
            } else {
                let freeDiskGib = legacyFreeDiskGib()
                let requiredDiskGib = resolved.downloadSizeGib + modelDownloadHeadroomGib
                if (freeDiskGib ?? 0) < requiredDiskGib {
                    issue = (
                        freeDiskGib == nil ? "Could not verify free storage" : "Not enough free storage",
                        "Downloading \(model) requires about \(requiredDiskGib.formatted()) GiB of free storage on the Ollama model volume.",
                        "Check available space in the Ollama model directory, then try setup again."
                    )
                }
            }
        }
        if let issue {
            resolved.outcome = "cannot_run"
            resolved.canProceed = false
            resolved.headline = issue.headline
            resolved.message = issue.message
            resolved.fixHint = issue.hint
        } else if modelChanged || legacyStorageBlockedQwen {
            if legacyStorageBlockedQwen {
                resolved.outcome = "ready"
                resolved.canProceed = true
                resolved.fixHint = nil
            }
            resolved.headline = "This Mac can run Hearth"
            resolved.message = "Hearth is set up to use \(model). Make sure this model is available in Ollama."
        }
        return resolved
    }

    fileprivate static func storageIssue(
        for model: String, downloadSizeGib: Double, volume: OllamaModelVolume?
    ) -> (headline: String, message: String, hint: String)? {
        let requiredDiskGib = downloadSizeGib + modelDownloadHeadroomGib
        let target = volume?.name.map { "the “\($0)” volume" } ?? "the Ollama model volume"
        guard let freeDiskGib = volume?.freeDiskGib, freeDiskGib.isFinite, freeDiskGib >= 0 else {
            return (
                "Could not verify free storage",
                "Could not verify free space on \(target) for downloading \(model).",
                "Check that Ollama is running and its model volume is mounted, then try setup again."
            )
        }
        guard freeDiskGib < requiredDiskGib else { return nil }
        return (
            "Not enough free storage",
            "Downloading \(model) requires about \(requiredDiskGib.formatted()) GiB of free space on \(target).",
            "Free up space on \(target), then try setup again."
        )
    }
}

struct BundledPreflightReport: Equatable {
    var supportsHearth: Bool
    var freeDiskGib: Double?
    var downloadSizeGib: Double?

    func shouldDeferDownload(modelReady: Bool, enabled: Bool) -> Bool {
        guard enabled, supportsHearth, !modelReady, let freeDiskGib else { return false }
        return freeDiskGib < (downloadSizeGib ?? 0) + modelDownloadHeadroomGib
    }
}

extension MacPreflightService {
    static let qwenOnboardingKey = "hearth.onboarding.qwen4Enabled"
    static var qwenEnabled: Bool { UserDefaults.standard.bool(forKey: qwenOnboardingKey) }
    private static let gib: UInt64 = 1 << 30
    static let qwen = "qwen4:35b-a3b"
    fileprivate static let qwenDownloadSizeGib = 36.0
    static let nanbeige = "nanbeige/Nanbeige4.3-3B:q6_k"

    fileprivate static func usesServerModelVolume(for model: String, qwenEnabled: Bool) -> Bool {
        qwenEnabled && model == qwen
    }

    static func recommendedModel(
        ramGib: UInt64 = ProcessInfo.processInfo.physicalMemory / gib,
        qwenEnabled: Bool = MacPreflightService.qwenEnabled
    ) -> String {
        if qwenEnabled && ramGib >= 48 { return qwen }
        if ramGib >= 8 { return nanbeige }
        return "llama3.2:1b"
    }

    private static func modelVolumeFreeDiskGib(environment: [String: String]) -> Double? {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let override = environment["OLLAMA_MODELS"]?.trimmingCharacters(in: .whitespacesAndNewlines)
        let modelPath = override.flatMap { $0.isEmpty ? nil : $0 } ?? home.path + "/.ollama/models"
        var modelDirectory = URL(fileURLWithPath: modelPath, isDirectory: true)
        while !FileManager.default.fileExists(atPath: modelDirectory.path), modelDirectory.path != "/" {
            modelDirectory.deleteLastPathComponent()
        }
        let capacity = try? modelDirectory.resolvingSymlinksInPath()
            .resourceValues(forKeys: [.volumeAvailableCapacityKey])
        return capacity?.volumeAvailableCapacity.map { Double($0) / Double(gib) }
    }

    static func qwenModelVolume(
        readServerArguments: () -> Data? = ollamaServerArguments,
        measure: (URL) -> OllamaModelVolume = { measureModelVolume(at: $0) }
    ) -> OllamaModelVolume? {
        guard let args = readServerArguments(), let directory = ollamaModelDirectory(from: args) else { return nil }
        // Ollama writes the large download files into blobs, which may itself be on another volume.
        return measure(directory.appendingPathComponent("blobs", isDirectory: true))
    }

    private static func ollamaServerArguments() -> Data? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/sbin/lsof")
        process.arguments = ["-nP", "-i4TCP:11434", "-sTCP:LISTEN", "-Fpn"]
        let output = Pipe()
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        guard (try? process.run()) != nil else { return nil }
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0, let fields = String(data: data, encoding: .utf8),
              let pid = ollamaListenerPID(in: fields) else { return nil }

        var selector = [CTL_KERN, KERN_PROCARGS2, pid]
        var size = 0
        guard sysctl(&selector, 3, nil, &size, nil, 0) == 0, size > MemoryLayout<Int32>.size else { return nil }
        var args = Data(count: size)
        let result = args.withUnsafeMutableBytes { sysctl(&selector, 3, $0.baseAddress, &size, nil, 0) }
        guard result == 0, size <= args.count else { return nil }
        return args.prefix(size)
    }

    static func ollamaListenerPID(in fields: String) -> Int32? {
        var candidate: Int32?
        var listeners: Set<Int32> = []
        for field in fields.split(separator: "\n") {
            if field.first == "p" {
                candidate = Int32(field.dropFirst())
            } else if field == "n127.0.0.1:11434" || field == "n*:11434", let candidate {
                listeners.insert(candidate)
            }
        }
        guard listeners.count == 1, let pid = listeners.first, pid > 0 else { return nil }
        return pid
    }

    private static func ollamaModelDirectory(from args: Data) -> URL? {
        let headerSize = MemoryLayout<Int32>.size
        guard args.count > headerSize else { return nil }
        let argumentCount = args.withUnsafeBytes { Int($0.loadUnaligned(as: Int32.self)) }
        let fields = args.dropFirst(headerSize).split(separator: 0, omittingEmptySubsequences: false)
        guard argumentCount >= 2,
              let executable = fields.first.flatMap({ String(bytes: $0, encoding: .utf8) }),
              URL(fileURLWithPath: executable).lastPathComponent.lowercased() == "ollama" else { return nil }

        // KERN_PROCARGS2 stores the executable path, padding, argv, then the launch environment.
        let argumentsAndEnvironment = fields.dropFirst().drop(while: \.isEmpty)
        guard argumentCount < argumentsAndEnvironment.count,
              argumentsAndEnvironment.prefix(argumentCount).dropFirst().contains(where: {
                  $0.elementsEqual("serve".utf8) || $0.elementsEqual("start".utf8)
              }) else { return nil }
        let environment = argumentsAndEnvironment.dropFirst(argumentCount).prefix(while: { !$0.isEmpty })
        var modelPath: String?
        var home: String?
        let modelsKey = "OLLAMA_MODELS=".utf8
        let homeKey = "HOME=".utf8
        for entry in environment {
            if modelPath == nil, entry.starts(with: modelsKey) {
                guard let value = String(bytes: entry.dropFirst(modelsKey.count), encoding: .utf8) else { return nil }
                modelPath = value.trimmingCharacters(in: .whitespacesAndNewlines)
                    .trimmingCharacters(in: CharacterSet(charactersIn: "\"'"))
            } else if home == nil, entry.starts(with: homeKey) {
                home = String(bytes: entry.dropFirst(homeKey.count), encoding: .utf8)
            }
        }
        if let modelPath, !modelPath.isEmpty {
            guard modelPath.hasPrefix("/") else { return nil }
            return URL(fileURLWithPath: modelPath, isDirectory: true).standardizedFileURL
        }
        guard let home, home.hasPrefix("/") else { return nil }
        return URL(fileURLWithPath: home, isDirectory: true)
            .appendingPathComponent(".ollama/models", isDirectory: true).standardizedFileURL
    }

    private static func mountPoint(containing directory: URL, under volumes: URL) -> URL? {
        guard directory.path.hasPrefix(volumes.path + "/"),
              let name = directory.pathComponents.dropFirst(volumes.pathComponents.count).first else { return nil }
        return volumes.appendingPathComponent(name, isDirectory: true)
    }

    static func measureModelVolume(
        at directory: URL,
        volumes: URL = URL(fileURLWithPath: "/Volumes", isDirectory: true),
        volumeRoot: (URL) -> URL? = { try? $0.resourceValues(forKeys: [.volumeURLKey]).volume }
    ) -> OllamaModelVolume {
        let configuredMount = mountPoint(containing: directory, under: volumes)
        var unavailable = OllamaModelVolume(name: configuredMount?.lastPathComponent, freeDiskGib: nil)
        var ancestor = directory
        var info = stat()
        while lstat(ancestor.path, &info) != 0 {
            guard errno == ENOENT, ancestor.path != "/" else { return unavailable }
            ancestor.deleteLastPathComponent()
        }
        guard let path = realpath(ancestor.path, nil) else { return unavailable }
        defer { free(path) }
        let resolved = URL(fileURLWithPath: String(cString: path), isDirectory: true)
        // An unmounted volume can leave a directory under /Volumes on the startup disk.
        if let configuredMount, volumeRoot(configuredMount)?.path != configuredMount.path {
            return unavailable
        }
        let targetMount = mountPoint(containing: resolved, under: volumes)
        unavailable.name = targetMount?.lastPathComponent ?? unavailable.name
        if let targetMount, targetMount != configuredMount, volumeRoot(targetMount)?.path != targetMount.path {
            return unavailable
        }
        guard volumeRoot(resolved) != nil, let values = try? resolved.resourceValues(forKeys: [
            .isDirectoryKey, .volumeAvailableCapacityKey, .volumeIsReadOnlyKey, .volumeNameKey
        ]) else { return unavailable }
        unavailable.name = values.volumeName ?? unavailable.name
        guard values.isDirectory == true, values.volumeIsReadOnly == false,
              let available = values.volumeAvailableCapacity, available >= 0 else { return unavailable }
        return .init(name: unavailable.name, freeDiskGib: Double(available) / Double(gib))
    }

    static func evaluate(
        model: String, qwenEnabled: Bool = MacPreflightService.qwenEnabled,
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> BundledPreflightReport {
        var appleSilicon: Int32 = 0
        var size = MemoryLayout.size(ofValue: appleSilicon)
        // hw.optional.arm64 also identifies an Apple silicon Mac under Rosetta.
        let supported = sysctlbyname("hw.optional.arm64", &appleSilicon, &size, nil, 0) == 0
            && appleSilicon == 1
        return BundledPreflightReport(
            supportsHearth: supported,
            // First launch can start Ollama after this check. Verify Qwen storage at pull time.
            freeDiskGib: usesServerModelVolume(for: model, qwenEnabled: qwenEnabled)
                ? nil : modelVolumeFreeDiskGib(environment: environment),
            downloadSizeGib: estimatedDownloadGib(model: model)
        )
    }

    private static func estimatedDownloadGib(model: String) -> Double? {
        switch model.lowercased() {
        case qwen, "hearth-qwen4-35b-a3b": return qwenDownloadSizeGib
        case nanbeige.lowercased(), "hearth-nanbeige-nanbeige4.3-3b-q6_k": return 4
        case "llama3.2", "llama3.2:latest", "hearth-llama3.2": return 2
        case "llama3.2:1b", "hearth-llama3.2-1b": return 1.3
        default: return nil
        }
    }
}

enum OllamaPullProgress: Equatable {
    case idle
    case working(String)
    case finished
    case failed(String)
}

extension OllamaService {
    /// The setup wizard can only ask local Ollama to download an approved registry model.
    static func pullModel(
        _ modelName: String, findExecutable: () -> String? = ollamaExecutable,
        qwenEnabled: Bool = MacPreflightService.qwenEnabled,
        qwenVolume: @escaping @Sendable () -> OllamaModelVolume? = { MacPreflightService.qwenModelVolume() },
        onLine: @escaping @Sendable (String) -> Void
    ) async -> OllamaPullProgress {
        guard modelName == MacPreflightService.qwen || modelName == MacPreflightService.nanbeige else {
            return .failed("Download this model manually in Ollama, then check again.")
        }
        guard let ollamaPath = findExecutable() else {
            return .failed("Ollama is not available yet.")
        }
        if MacPreflightService.usesServerModelVolume(for: modelName, qwenEnabled: qwenEnabled) {
            let volume = await Task.detached(priority: .utility, operation: qwenVolume).value
            if let issue = MacPreflightService.storageIssue(
                for: modelName, downloadSizeGib: MacPreflightService.qwenDownloadSizeGib, volume: volume
            ) {
                return .failed(issue.message)
            }
        }

        return await withCheckedContinuation { continuation in
            let process = Process()
            process.executableURL = URL(fileURLWithPath: ollamaPath)
            process.arguments = ["pull", "--", modelName]
            var environment = ProcessInfo.processInfo.environment
            environment["OLLAMA_HOST"] = "http://127.0.0.1:11434"
            process.environment = environment
            let out = Pipe()
            process.standardOutput = out
            process.standardError = out
            out.fileHandleForReading.readabilityHandler = { handle in
                let chunk = String(data: handle.availableData, encoding: .utf8) ?? ""
                let lines = chunk.split(whereSeparator: \.isNewline)
                for line in lines {
                    let text = String(line).trimmingCharacters(in: .whitespaces)
                    if !text.isEmpty {
                        onLine(text)
                    }
                }
            }
            process.terminationHandler = { proc in
                out.fileHandleForReading.readabilityHandler = nil
                if proc.terminationStatus == 0 {
                    continuation.resume(returning: .finished)
                } else {
                    continuation.resume(returning: .failed("Model download did not finish."))
                }
            }
            do {
                try process.run()
            } catch {
                continuation.resume(returning: .failed("Model download could not start."))
            }
        }
    }

    static func ollamaExecutable() -> String? {
        which("ollama") ?? ["/usr/local/bin/ollama", "/opt/homebrew/bin/ollama"]
            .first(where: FileManager.default.isExecutableFile(atPath:))
    }

    private static func which(_ name: String) -> String? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/which")
        process.arguments = [name]
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = Pipe()
        do {
            try process.run()
            process.waitUntilExit()
            guard process.terminationStatus == 0 else { return nil }
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let path = String(data: data, encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines)
            return path?.isEmpty == false ? path : nil
        } catch {
            return nil
        }
    }
}
