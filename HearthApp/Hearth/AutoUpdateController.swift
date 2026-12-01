import Foundation

/// Sparkle auto-update placeholder (M7). See `docs/auto-update.md`.
///
/// Production feed URL, EdDSA keys, and notarized builds require David's Apple Developer
/// account (see `docs/RISKS.md` #15). Keep disabled until the first notarized release.
enum AutoUpdateController {
    /// Flip to `true` only after Sparkle SPM dependency and hosted `appcast.xml` exist.
    static let isEnabled = false

    /// Placeholder — replace with a real HTTPS appcast when hosting is ready.
    static let feedURLPlaceholder = "https://hearth.example.com/appcast.xml"

    /// No-op today. Future: `SUUpdater.shared().checkForUpdates(nil)` (Sparkle 2.x).
    static func checkForUpdatesIfNeeded() {
        guard isEnabled else { return }
        // Integrate Sparkle after Developer ID + appcast (docs/auto-update.md).
    }
}