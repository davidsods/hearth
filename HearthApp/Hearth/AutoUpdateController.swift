import Foundation

/// Sparkle auto-update placeholder (M7). See `docs/auto-update.md`.
///
/// Appcast is hosted on GitHub Pages; release ZIPs on GitHub Releases. Sparkle SPM and
/// `isEnabled` stay off until David adds the framework and (optionally) Developer ID builds.
enum AutoUpdateController {
    /// Flip to `true` only after Sparkle SPM is linked and EdDSA public key is in `Info.plist`.
    static let isEnabled = false

    /// Canonical feed — must match `hearth_daemon.release_config.SPARKLE_APPCAST_FEED_URL`.
    static let feedURL = "https://raw.githubusercontent.com/davidsods/hearth-releases/main/appcast.xml"

    /// No-op today. Future: Sparkle 2.x `SPUUpdater` with `feedURL` above.
    static func checkForUpdatesIfNeeded() {
        guard isEnabled else { return }
        // Integrate Sparkle after SPM + SUPublicEDKey (docs/auto-update.md).
    }
}