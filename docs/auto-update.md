# Auto-update (Sparkle placeholder — M7)

Production Hearth installs should update with **signed deltas** and no Terminal. The architecture target is [Sparkle](https://sparkle-project.org/) 2.x inside `Hearth.app`.

## Current status (private beta)

| Piece | Status |
|-------|--------|
| `HearthApp/Hearth/AutoUpdateController.swift` | **Stub** — `isEnabled = false`, no Sparkle dependency yet |
| Appcast URL | Placeholder only — **David** must host `appcast.xml` + release DMG/ZIP |
| EdDSA / Apple signing | Blocked on Developer ID + notarization ([RISKS.md](./RISKS.md) #15) |

The stub documents the integration point so Sparkle can land without reshaping the app shell.

## Planned wiring (post–Developer ID)

1. Add Sparkle via Swift Package Manager to `HearthApp`.
2. Set `SUFeedURL` in `Info.plist` to the hosted appcast (HTTPS).
3. Generate Sparkle **EdDSA** keys; store the private key in a team secret store (never commit).
4. CI (or release script on a Mac) builds a notarized `.app`, publishes to object storage or a static host, and updates `appcast.xml`.
5. Flip `AutoUpdateController.isEnabled` to `true` after the first notarized beta build.

## Manual updates (now)

Private beta testers should replace the `.app` from a build David distributes, or re-run from Xcode with **Sign to Run Locally**. Daemon code updates separately via the app’s editable install until wheels are bundled inside the app ([RISKS.md](./RISKS.md) #16).

## Risks

- Unsigned or dev-signed apps cannot use Sparkle’s secure update path in production.
- Auto-update without notarization trains users to bypass Gatekeeper — avoid for non-team machines.