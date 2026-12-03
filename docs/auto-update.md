# Auto-update (Sparkle + GitHub)

Production Hearth installs should update with **signed archives** and no Terminal. The target is [Sparkle](https://sparkle-project.org/) 2.x inside `Hearth.app`.

## Current status

| Piece | Status |
|-------|--------|
| `HearthApp/Hearth/AutoUpdateController.swift` | **Stub** — `isEnabled = false`, no Sparkle SPM yet; **feed URL wired** to GitHub Pages |
| `docs/appcast.xml` | Seed channel; release workflow appends `<item>` entries |
| `.github/workflows/macos-app-release.yml` | **macOS** — dev-signed build, GitHub Release ZIP, signed appcast |
| `.github/workflows/macos-build.yml` | **macOS** — compile-only on `HearthApp/` changes |
| Apple notarization / Developer ID | **Not in CI** — David-only when ready ([RISKS.md](./RISKS.md) #15) |

## Appcast URLs (free hosting)

| Role | URL |
|------|-----|
| **Sparkle feed (canonical)** | `https://davidsods.github.io/hearth/appcast.xml` |
| **Source in repo** | [`docs/appcast.xml`](./appcast.xml) |
| **Release binaries** | `https://github.com/davidsods/hearth/releases` |
| **Enclosure pattern** | `https://github.com/davidsods/hearth/releases/download/<tag>/Hearth-<version>.zip` |

**One-time (David):** GitHub → **Settings → Pages** → Build from branch **`main`**, folder **`/docs`**.  
`docs/.nojekyll` is committed so `appcast.xml` is served as static XML.

Constants for CI/tests: `src/hearth_daemon/release_config.py`.

## Cut a dev-signed release

1. Ensure `HearthApp/Hearth/Info.plist` `CFBundleShortVersionString` / `CFBundleVersion` match the release you want.
2. Run workflow [**macOS app release (Sparkle)**](../.github/workflows/macos-app-release.yml):
   - **workflow_dispatch** with tag `hearth-v0.7.0`, **or**
   - `git tag hearth-v0.7.0 && git push origin hearth-v0.7.0`
3. Workflow builds with adhoc signing (`CODE_SIGN_IDENTITY=-`), uploads `Hearth-<version>.zip`, updates `docs/appcast.xml`, publishes the release, and pushes the appcast commit to `main`.

## Sparkle EdDSA keys (GitHub Actions secrets)

EdDSA signing proves update authenticity. Generate once on a Mac (never commit the private key).

### Option A — export from Sparkle tools (recommended)

```bash
SPARKLE_VERSION=2.6.4
curl -fsSL -o /tmp/Sparkle.tar.xz \
  "https://github.com/sparkle-project/Sparkle/releases/download/${SPARKLE_VERSION}/Sparkle-${SPARKLE_VERSION}.tar.xz"
tar -xJf /tmp/Sparkle.tar.xz -C /tmp
/tmp/Sparkle/bin/generate_keys
# Keys are stored in your login keychain by default.

# Export for CI (prompts for keychain access):
/tmp/Sparkle/bin/generate_keys -x /tmp/hearth-sparkle-private-key.txt
cat /tmp/hearth-sparkle-private-key.txt   # → GitHub secret (see below)
/tmp/Sparkle/bin/generate_keys -p         # prints public key → second secret + Info.plist later
```

### Option B — key already in keychain

```bash
find /path/to/Sparkle-* -name generate_keys -exec {} -x /tmp/hearth-sparkle-private-key.txt \;
find /path/to/Sparkle-* -name generate_keys -exec {} -p \;
```

### GitHub repository secrets

| Secret name | Value |
|-------------|--------|
| `SPARKLE_EDDSA_PRIVATE_KEY` | Full text of the exported **private** key file (multiline OK) |
| `SPARKLE_EDDSA_PUBLIC_KEY` | Public key string from `generate_keys -p` (for `SUPublicEDKey` when Sparkle SPM lands) |

Repo → **Settings → Secrets and variables → Actions → New repository secret**.

If `SPARKLE_EDDSA_PRIVATE_KEY` is missing, releases still ship but appcast `<enclosure>` entries are **unsigned** (fine for pipeline smoke tests only).

### Wire public key in the app (after adding Sparkle SPM)

1. Add Sparkle 2.x via Swift Package Manager to `HearthApp`.
2. Set in `Info.plist`:
   - `SUFeedURL` → same URL as `AutoUpdateController.feedURL`
   - `SUPublicEDKey` → value of `SPARKLE_EDDSA_PUBLIC_KEY`
3. Flip `AutoUpdateController.isEnabled` to `true` for dogfood builds.

## Production (post–Developer ID)

When David has a **Developer ID Application** certificate:

1. Import cert into a GitHub **Actions macOS runner secret store** or use manual release on a trusted Mac (do **not** put Apple passwords in the workflow without documented secret names).
2. Replace adhoc `CODE_SIGN_IDENTITY=-` in `macos-app-release.yml` with `Developer ID Application: …` and add `notarytool` + staple steps — **out of scope until David requests it**.
3. Keep the same appcast URL; testers get notarized builds via Sparkle.

## Manual updates (now)

Private beta testers can install from **GitHub Releases** or rebuild from Xcode (**Sign to Run Locally**). Release builds bundle **hearth-daemon** (wheels + python-build-standalone) inside `Hearth.app`; default `install-dev.sh` uses **`HEARTH_DOWNLOAD_BASE`** without `gh`. See [build-vs-buy.md](./build-vs-buy.md).

## Risks

- Dev-signed / adhoc builds are not for wide distribution; Gatekeeper will block or warn ([RISKS.md](./RISKS.md) #15).
- Unsigned appcast enclosures are rejected by Sparkle’s secure updater — configure EdDSA before enabling Sparkle in the app.