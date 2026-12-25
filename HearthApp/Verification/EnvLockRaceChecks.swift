import Foundation

/// Pauses model replacement at the write boundary while the legacy installer tries to save a rollback.
@main
struct EnvLockRaceChecks {
    static func main() throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let paths = HearthPaths(support: root)
        try FileManager.default.createDirectory(at: paths.appSupportDirectory, withIntermediateDirectories: true)
        let original = Data("# Keep this comment\nHEARTH_LOG_LEVEL=DEBUG\nHEARTH_OLLAMA_MODEL=nanbeige/Nanbeige4.3-3B:q6_k\n".utf8)
        try original.write(to: paths.envFile)
        let rollbackText = "# Legacy installer rollback\nHEARTH_OLLAMA_MODEL=nanbeige/Nanbeige4.3-3B:q6_k\n"

        let entered = DispatchSemaphore(value: 0)
        let release = DispatchSemaphore(value: 0)
        let done = DispatchSemaphore(value: 0)
        DispatchQueue.global().async {
            try? OnboardingStore.replaceModel("qwen4:35b-a3b", at: paths) { data, url in
                entered.signal()
                release.wait()
                try data.write(to: url, options: .atomic)
            }
            done.signal()
        }
        guard entered.wait(timeout: .now() + 5) == .success else {
            throw CocoaError(.fileWriteUnknown)
        }

        let installer = Process()
        installer.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        installer.arguments = [
            "-c",
            """
            import fcntl, pathlib, sys
            path = sys.argv[1]
            lock = open(path + ".lock", "a"); fcntl.flock(lock, fcntl.LOCK_EX)
            pathlib.Path(path).write_text(sys.argv[2], encoding="utf-8")
            """,
            paths.envFile.path,
            rollbackText,
        ]
        try installer.run()
        Thread.sleep(forTimeInterval: 0.6)
        let during = try String(contentsOf: paths.envFile, encoding: .utf8)
        let installerBlocked = installer.isRunning && during == String(decoding: original, as: UTF8.self)
        release.signal()
        _ = done.wait(timeout: .now() + 5)
        installer.waitUntilExit()
        let after = try String(contentsOf: paths.envFile, encoding: .utf8)
        let result: [String: Any] = [
            "installerBlockedAtBoundary": installerBlocked,
            "rollbackPreserved": after == rollbackText,
            "after": after,
        ]
        FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]))
    }
}
