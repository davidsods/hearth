import Foundation
import Security

enum TelegramPairingStore {
    private static let pendingName = "telegram-pairing-pending.json"
    private static let doneName = "telegram-pairing-done.json"

    static func pendingURL() -> URL {
        HearthPaths.shared.appSupportDirectory
            .appendingPathComponent("secrets", isDirectory: true)
            .appendingPathComponent(pendingName)
    }

    static func doneURL() -> URL {
        HearthPaths.shared.appSupportDirectory
            .appendingPathComponent("secrets", isDirectory: true)
            .appendingPathComponent(doneName)
    }

    static func generateCode() -> String {
        let alphabet = Array("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")
        var bytes = [UInt8](repeating: 0, count: 4)
        _ = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        let suffix = bytes.map { alphabet[Int($0) % alphabet.count] }.map(String.init).joined()
        return "HEARTH-\(suffix)"
    }

    static func writePending(code: String, ttlSeconds: Int = 1800) throws {
        let dir = pendingURL().deletingLastPathComponent()
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let expires = Int(Date().timeIntervalSince1970) + ttlSeconds
        let payload: [String: Any] = ["v": 1, "code": code.uppercased(), "expires_at": expires]
        let data = try JSONSerialization.data(withJSONObject: payload)
        try data.write(to: pendingURL(), options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: pendingURL().path)
        try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
        if FileManager.default.fileExists(atPath: doneURL().path) {
            try? FileManager.default.removeItem(at: doneURL())
        }
    }

    static func pairingCompletedOnDisk() -> Bool {
        FileManager.default.fileExists(atPath: doneURL().path)
    }
}