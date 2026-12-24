import Foundation

private let modelDownloadHeadroomGib = 1.0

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
    static func evaluate(repoRoot: URL) async -> MacPreflightReport? {
        let moduleRoot = repoRoot.appendingPathComponent("src", isDirectory: true)
        let checker = moduleRoot.appendingPathComponent("hearth_daemon/mac_preflight.py")
        guard FileManager.default.fileExists(atPath: checker.path) else { return nil }

        let python = "/usr/bin/python3"
        guard FileManager.default.isExecutableFile(atPath: python) else { return nil }

        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        var env = ProcessInfo.processInfo.environment
        let preferredModel = preferredOnboardingModel(at: .shared, environment: env, qwenEnabled: qwenEnabled)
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
                    in: report, preferredModel: preferredModel,
                    modelVolumeFreeDiskGib: modelVolumeFreeDiskGib(environment: environment)
                ))
            }
            do {
                try process.run()
            } catch {
                continuation.resume(returning: nil)
            }
        }
    }

    static func preferredOnboardingModel(
        at paths: HearthPaths, environment: [String: String], qwenEnabled: Bool
    ) -> String? {
        EnvConfigStore.configuredModel(at: paths, environment: environment)
            ?? (qwenEnabled ? recommendedModel(qwenEnabled: true) : nil)
    }

    static func resolvingModel(
        in report: MacPreflightReport, preferredModel: String?, modelVolumeFreeDiskGib: Double?
    ) -> MacPreflightReport {
        guard let model = preferredModel else { return report }
        let modelChanged = model != report.chosenModel
        var resolved = report
        resolved.chosenModel = model
        resolved.downloadSizeGib = estimatedDownloadGib(model: model) ?? (modelChanged ? 0 : report.downloadSizeGib)
        guard report.canProceed else { return resolved }

        let modelInstalled = report.facts.preferredBaseModel == model && report.facts.ollamaModelInstalled == true
        let requiredDiskGib = resolved.downloadSizeGib + modelDownloadHeadroomGib
        if resolved.downloadSizeGib > 0, !modelInstalled, (modelVolumeFreeDiskGib ?? 0) < requiredDiskGib {
            resolved.outcome = "cannot_run"
            resolved.canProceed = false
            resolved.headline = modelVolumeFreeDiskGib == nil ? "Could not verify free storage" : "Not enough free storage"
            resolved.message = "Downloading \(model) requires about \(requiredDiskGib.formatted()) GiB of free storage on the Ollama model volume."
            resolved.fixHint = "Check available space in the Ollama model directory, then try setup again."
        } else if modelChanged {
            resolved.headline = "This Mac can run Hearth"
            resolved.message = "Hearth is set up to use \(model). Make sure this model is available in Ollama."
        }
        return resolved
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
    static let nanbeige = "nanbeige/Nanbeige4.3-3B:q6_k"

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

    static func evaluate(model: String) -> BundledPreflightReport {
        var appleSilicon: Int32 = 0
        var size = MemoryLayout.size(ofValue: appleSilicon)
        // hw.optional.arm64 also identifies an Apple silicon Mac under Rosetta.
        let supported = sysctlbyname("hw.optional.arm64", &appleSilicon, &size, nil, 0) == 0
            && appleSilicon == 1
        return BundledPreflightReport(
            supportsHearth: supported,
            freeDiskGib: modelVolumeFreeDiskGib(environment: ProcessInfo.processInfo.environment),
            downloadSizeGib: estimatedDownloadGib(model: model)
        )
    }

    private static func estimatedDownloadGib(model: String) -> Double? {
        switch model.lowercased() {
        case qwen, "hearth-qwen4-35b-a3b": return 36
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
        onLine: @escaping @Sendable (String) -> Void
    ) async -> OllamaPullProgress {
        guard modelName == MacPreflightService.qwen || modelName == MacPreflightService.nanbeige else {
            return .failed("Download this model manually in Ollama, then check again.")
        }
        guard let ollamaPath = findExecutable() else {
            return .failed("Ollama is not available yet.")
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

    private static func ollamaExecutable() -> String? {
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
