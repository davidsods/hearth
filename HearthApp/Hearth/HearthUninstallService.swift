import AppKit
import Foundation

/// Runs `scripts/uninstall-dev.sh` for menu-driven reset (never logs secrets).
enum HearthUninstallMode: String, Equatable {
    case keepData = "keep-data"
    case removeEverything = "remove-everything"
}

enum HearthUninstallService {
    /// Removes the profile's owned stores using the filesystem paths in the uninstall plan.
    static func resetData(paths: HearthPaths, home: URL) throws {
        let support = paths.appSupportDirectory
        let stores = [
            FirstLocalChatHistory.file(in: support),
            support.appendingPathComponent("local-chat-v2.json"),
            support.appendingPathComponent("workspace-chats"),
            support.appendingPathComponent("workspace-drafts.json"),
            support.appendingPathComponent("imessage-inbox.jsonl"),
            paths.dataDirectory,
            paths.logsDirectory,
            paths.envFile,
            support.appendingPathComponent("secrets"),
            home.appendingPathComponent(".hearth/telegram-bot-token"),
            home.appendingPathComponent("Library/Preferences/com.hearth.app.plist"),
            home.appendingPathComponent("Library/Caches/com.hearth.app"),
            home.appendingPathComponent("Library/Saved Application State/com.hearth.app.savedState"),
        ]
        for store in stores {
            do {
                try FileManager.default.removeItem(at: store)
            } catch CocoaError.fileNoSuchFile {
                // A fresh profile or an earlier reset can leave this store absent.
            }
        }
    }

    private static var protectionRequested: Bool {
        let flag = ProcessInfo.processInfo.environment["HEARTH_NB_KEYCHAIN_DATA_PROTECTION"] ?? ""
        return ["1", "true", "yes", "on"].contains(flag.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
    }

    private static var protectedUninstall: Bool {
        protectionRequested || HearthPaths.shared.usesProtectedNbRuntime || FileManager.default.fileExists(
            atPath: HearthPaths.protectedSupport.appendingPathComponent("releases").path
        )
    }

    static func uninstallScriptURL() -> URL? {
        let fm = FileManager.default
        let paths = HearthPaths.shared
        if let repo = paths.defaultRepoRootFromBundle() {
            let script = repo.appendingPathComponent("scripts/uninstall-dev.sh")
            if fm.fileExists(atPath: script.path) {
                return script
            }
        }
        let homeScript = fm.homeDirectoryForCurrentUser
            .appendingPathComponent("hearth/scripts/uninstall-dev.sh")
        if fm.fileExists(atPath: homeScript.path) {
            return homeScript
        }
        return nil
    }

    static func planSummary(for mode: HearthUninstallMode) -> String {
        switch mode {
        case .keepData:
            return """
            Removes:
            • Hearth.app
            • Daemon LaunchAgents (com.hearth.daemon and com.hearth.nb)

            Keeps:
            • Application Support (hearth.db, logs, .env, venv)
            • Preferences and Telegram connection
            • Ollama and local models
            """
        case .removeEverything:
            return """
            Removes:
            • Hearth.app and LaunchAgents (com.hearth.daemon and com.hearth.nb)
            • All Application Support data, logs, and Telegram secrets
            • Preferences, caches, and saved app state
            • Installer-managed clone, Homebrew Ollama/python (when receipt says so)
            • Legacy token files and Hearth Keychain items (if any)
            \(protectedUninstall ? "• Protected runtime and its Keychain items. Terminal may ask for your administrator password." : "")

            Ollama models: only if you confirm removing them in the script.
            """
        }
    }

    @MainActor
    static func confirmThenRun(mode: HearthUninstallMode, removeOllamaModels: Bool) async -> String? {
        guard let script = uninstallScriptURL() else {
            return "Uninstall script not found. Reinstall from the repo or run install-dev.sh."
        }
        let alert = NSAlert()
        alert.messageText = mode == .keepData ? "Uninstall, keep my data?" : "Remove everything?"
        alert.informativeText = planSummary(for: mode)
        alert.alertStyle = .warning
        alert.addButton(withTitle: "Continue")
        alert.addButton(withTitle: "Cancel")
        let response = alert.runModal()
        guard response == .alertFirstButtonReturn else { return nil }

        var args = [script.path, "--\(mode.rawValue)", "--yes"]
        if mode == .removeEverything, removeOllamaModels {
            args.append("--remove-ollama-models")
        }
        do {
            if mode == .removeEverything, protectedUninstall {
                try openUninstallInTerminal(arguments: args)
                return nil
            }
            let output = try await runBashScript(executable: "/bin/bash", arguments: args)
            let trimmed = output.trimmingCharacters(in: .whitespacesAndNewlines)
            if mode == .removeEverything {
                NSApplication.shared.terminate(nil)
            }
            return trimmed.isEmpty ? "Uninstall finished." : String(trimmed.suffix(2000))
        } catch {
            return error.localizedDescription
        }
    }

    // Terminal keeps the sudo prompt and purge errors visible after Hearth quits.
    private static func openUninstallInTerminal(arguments: [String]) throws {
        let fm = FileManager.default
        let dir = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try fm.createDirectory(at: dir, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        let command = dir.appendingPathComponent("Uninstall Hearth.command")
        func quote(_ value: String) -> String { "'" + value.replacingOccurrences(of: "'", with: "'\\''") + "'" }
        let enable = protectionRequested ? "export HEARTH_NB_KEYCHAIN_DATA_PROTECTION=1\n" : ""
        let appPath = quote(HearthPaths.shared.appBundleURL.path)
        let launch = "#!/bin/bash\n/bin/rm -f -- \"$0\"\n/bin/rmdir \(quote(dir.path))\n\(enable)export HEARTH_UNINSTALL_APP_PATH=\(appPath)\nexec /bin/bash \(arguments.map(quote).joined(separator: " "))\n"
        do {
            try launch.write(to: command, atomically: true, encoding: .utf8)
            try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: command.path)
            guard NSWorkspace.shared.open(command) else { throw CocoaError(.fileReadUnknown) }
        } catch {
            try? fm.removeItem(at: dir)
            throw error
        }
    }

    private static func runBashScript(executable: String, arguments: [String]) async throws -> String {
        try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let process = Process()
                process.executableURL = URL(fileURLWithPath: executable)
                process.arguments = arguments
                let pipe = Pipe()
                process.standardOutput = pipe
                process.standardError = pipe
                do {
                    try process.run()
                    process.waitUntilExit()
                    let data = pipe.fileHandleForReading.readDataToEndOfFile()
                    let text = String(data: data, encoding: .utf8) ?? ""
                    if process.terminationStatus != 0 {
                        continuation.resume(throwing: NSError(
                            domain: "HearthUninstall",
                            code: Int(process.terminationStatus),
                            userInfo: [NSLocalizedDescriptionKey: text.isEmpty ? "Uninstall failed" : text]
                        ))
                    } else {
                        continuation.resume(returning: text)
                    }
                } catch {
                    continuation.resume(throwing: error)
                }
            }
        }
    }
}
