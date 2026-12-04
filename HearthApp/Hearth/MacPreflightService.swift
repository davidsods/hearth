import Foundation

struct MacPreflightReport: Equatable, Decodable {
    struct Facts: Equatable, Decodable {
        var cpuArch: String
        var ramGib: Int
        var freeDiskGib: Double
        var macosProductVersion: String
        var ollamaCliInstalled: Bool
        var ollamaApiRunning: Bool

        enum CodingKeys: String, CodingKey {
            case cpuArch = "cpu_arch"
            case ramGib = "ram_gib"
            case freeDiskGib = "free_disk_gib"
            case macosProductVersion = "macos_product_version"
            case ollamaCliInstalled = "ollama_cli_installed"
            case ollamaApiRunning = "ollama_api_running"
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
        process.arguments = ["-m", "hearth_daemon.mac_preflight"]
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = moduleRoot.path
        process.environment = env
        process.currentDirectoryURL = moduleRoot

        let outPipe = Pipe()
        process.standardOutput = outPipe
        process.standardError = Pipe()

        return await withCheckedContinuation { continuation in
            process.terminationHandler = { _ in
                let data = outPipe.fileHandleForReading.readDataToEndOfFile()
                guard !data.isEmpty,
                      let report = try? JSONDecoder().decode(MacPreflightReport.self, from: data)
                else {
                    continuation.resume(returning: nil)
                    return
                }
                continuation.resume(returning: report)
            }
            do {
                try process.run()
            } catch {
                continuation.resume(returning: nil)
            }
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
  /// Pulls a model locally and forwards plain progress lines (no network except localhost Ollama).
    static func pullModel(_ modelName: String, onLine: @escaping @Sendable (String) -> Void) async -> OllamaPullProgress {
        let trimmed = modelName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .failed("Model name is empty.") }
        let ollamaPath = which("ollama")
        guard let ollamaPath else {
            return .failed("Ollama is not available yet.")
        }

        return await withCheckedContinuation { continuation in
            let process = Process()
            process.executableURL = URL(fileURLWithPath: ollamaPath)
            process.arguments = ["pull", trimmed]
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