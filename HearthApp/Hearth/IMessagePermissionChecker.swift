#if os(macOS)
import AppKit
import Foundation

/// macOS privacy panes for guided onboarding (exact `Privacy_*` anchors).
enum IMessageSystemSettingsLink {
    static let fullDiskAccess =
        URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles")!
    static let automation =
        URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation")!

    static func open(_ url: URL) {
        NSWorkspace.shared.open(url)
    }
}

struct IMessagePermissionStatus: Equatable {
    var fullDiskAccessOK: Bool
    var automationOK: Bool
    var chatDBDetail: String
    var automationDetail: String

    var allGranted: Bool { fullDiskAccessOK && automationOK }
}

protocol IMessagePermissionChecking: Sendable {
    func checkFullDiskAccess() -> (ok: Bool, detail: String)
    func checkAutomation() async -> (ok: Bool, detail: String)
    func triggerAutomationPrompt() async
}

/// Verifies chat.db readability (Full Disk Access) and Messages AppleScript (Automation).
struct IMessagePermissionChecker: IMessagePermissionChecking {
    static let chatDBURL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Messages/chat.db")

    private let runner: AppleScriptRunning

    init(runner: AppleScriptRunning = OsascriptRunner()) {
        self.runner = runner
    }

    func checkFullDiskAccess() -> (ok: Bool, detail: String) {
        let path = Self.chatDBURL.path
        guard FileManager.default.fileExists(atPath: path) else {
            return (
                false,
                "Messages database not found yet — enable Full Disk Access for Hearth, then open Messages once."
            )
        }
        do {
            let handle = try FileHandle(forReadingFrom: Self.chatDBURL)
            defer { try? handle.close() }
            let prefix = try handle.read(upToCount: 32)
            guard let prefix, !prefix.isEmpty else {
                return (false, "Could not read chat.db — turn on Full Disk Access for Hearth in System Settings.")
            }
            return (true, "Hearth can read your Messages database (chat.db).")
        } catch {
            return (
                false,
                "Could not read chat.db — in Privacy & Security → Full Disk Access, enable the toggle next to Hearth."
            )
        }
    }

    func checkAutomation() async -> (ok: Bool, detail: String) {
        let script = """
        tell application "Messages"
            return count of accounts
        end tell
        """
        let result = await runner.run(script: script)
        switch result {
        case .success:
            return (true, "Hearth is allowed to control Messages for sending replies.")
        case .denied:
            return (
                false,
                "Automation not granted — in Privacy & Security → Automation, enable Hearth → Messages."
            )
        case .failed(let message):
            return (false, message)
        }
    }

    /// Harmless AppleScript that surfaces the Automation consent dialog when not yet granted.
    func triggerAutomationPrompt() async {
        _ = await checkAutomation()
    }

    func evaluate() async -> IMessagePermissionStatus {
        let disk = checkFullDiskAccess()
        let auto = await checkAutomation()
        return IMessagePermissionStatus(
            fullDiskAccessOK: disk.ok,
            automationOK: auto.ok,
            chatDBDetail: disk.detail,
            automationDetail: auto.detail
        )
    }
}

enum AppleScriptRunResult: Equatable {
    case success
    case denied
    case failed(String)
}

protocol AppleScriptRunning: Sendable {
    func run(script: String) async -> AppleScriptRunResult
}

struct OsascriptRunner: AppleScriptRunning {
    func run(script: String) async -> AppleScriptRunResult {
        await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let process = Process()
                process.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
                process.arguments = ["-e", script]
                let stderr = Pipe()
                process.standardError = stderr
                process.standardOutput = FileHandle.nullDevice

                do {
                    try process.run()
                } catch {
                    continuation.resume(returning: .failed(error.localizedDescription))
                    return
                }
                process.waitUntilExit()

                if process.terminationStatus == 0 {
                    continuation.resume(returning: .success)
                    return
                }

                let errData = stderr.fileHandleForReading.readDataToEndOfFile()
                let errText = String(data: errData, encoding: .utf8)?
                    .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""

                if errText.contains("-1743")
                    || errText.contains("-1708")
                    || errText.localizedCaseInsensitiveContains("not authorized")
                    || errText.localizedCaseInsensitiveContains("not allowed")
                {
                    continuation.resume(returning: .denied)
                } else {
                    let detail = errText.isEmpty
                        ? "Messages automation check failed (code \(process.terminationStatus))."
                        : errText
                    continuation.resume(returning: .failed(detail))
                }
            }
        }
    }
}
#endif