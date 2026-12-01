#if os(macOS)
import Foundation

/// Scaffold for forwarding inbound iMessage events to the Python daemon inbox.
///
/// Production inbound capture requires David's decision on Automation vs IMCore.
/// This type appends JSON lines matching `docs/imessage.md` at `inboxURL`.
@MainActor
final class IMessageBridge: ObservableObject {
    static let shared = IMessageBridge()

  @Published private(set) var lastError: String?

    private init() {}

    /// Default inbox location matches `HEARTH_IMESSAGE_INBOX_PATH` when using Application Support.
    var inboxURL: URL {
        HearthPaths.applicationSupport
            .appendingPathComponent("imessage-inbox.jsonl")
    }

    /// Append one inbound message for the daemon poll loop.
    func recordInbound(senderId: String, text: String, displayName: String? = nil) {
        let payload: [String: String] = [
            "sender_id": senderId,
            "text": text,
            "display_name": displayName ?? "",
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: payload),
              let line = String(data: data, encoding: .utf8)
        else {
            lastError = "Failed to encode iMessage inbox line."
            return
        }
        let record = line + "\n"
        do {
            if FileManager.default.fileExists(atPath: inboxURL.path) {
                let handle = try FileHandle(forWritingTo: inboxURL)
                defer { try? handle.close() }
                try handle.seekToEnd()
                if let encoded = record.data(using: .utf8) {
                    try handle.write(contentsOf: encoded)
                }
            } else {
                try record.write(to: inboxURL, atomically: true, encoding: .utf8)
            }
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }
}
#endif