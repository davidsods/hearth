# Auto-update (Sparkle + GitHub)

Production Hearth installs should update with **signed archives** and no Terminal. The target is [Sparkle](https://sparkle-project.org/) 2.x inside `Hearth.app`.

## Current status

| Piece | Status |
|-------|--------|
| `HearthApp/Hearth/AutoUpdateController.swift` | **Stub** — `isEnabled = false`, no Sparkle SPM yet; **feed URL wired** to public releases repo |
| `docs/appcast.xml` | Working copy in private repo; **canonical feed** lives on `davidsods/hearth-releases` |
| `.github/workflows/macos-app-release.yml` | **macOS** — dev-signed build, private + **public** GitHub Releases, signed appcast |
| `.github/workflows/macos-build.yml` | **macOS** — compile-only on `HearthApp/` changes |
| Apple notarization / Developer ID | **Not in CI** — David-only when ready ([RISKS.md](./RISKS.md) #15) |

## Appcast URLs (public, no auth)

| Role | URL |
|------|-----|
| **Sparkle feed (canonical)** | `https://raw.githubusercontent.com/davidsods/hearth-releases/main/appcast.xml` |
| **Working copy (private repo)** | [`docs/appcast.xml`](./appcast.xml) |
| **Release binaries (public)** | `https://github.com/davidsods/hearth-releases/releases` |
| **Enclosure pattern** | `https://github.com/davidsods/hearth-releases/releases/download/<tag>/Hearth-<version>.zip` |

The public **`davidsods/hearth-releases`** repository holds **only** release ZIPs, `appcast.xml`, and a README — never application source, `.env`, or tokens.

Constants for CI/tests: `src/hearth_daemon/release_config.py`.

## Cut a dev-signed release

1. Ensure `HearthApp/Hearth/Info.plist` `CFBundleShortVersionString` / `CFBundleVersion` match the release you want.
2. Add **`RELEASES_REPO_TOKEN`** to private-repo Actions secrets (fine-grained PAT, **Contents: Read and write** on `davidsods/hearth-releases` only). The release job fails with a plain error if this secret is missing.
3. Run workflow [**macOS app release (Sparkle)**](../.github/workflows/macos-app-release.yml):
   - **workflow_dispatch** with tag `hearth-v0.7.0`, **or**
   - `git tag hearth-v0.7.0 && git push origin hearth-v0.7.0`
4. Workflow builds with adhoc signing (`CODE_SIGN_IDENTITY=-`), uploads `Hearth-<version>.zip` to **both** the private repo release (optional mirror for team) and **`hearth-releases`**, updates `docs/appcast.xml`, pushes appcast to **`hearth-releases` `main`**, and commits a copy to private `main`.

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

### GitHub repository secrets (private `davidsods/hearth` repo)

| Secret name | Value |
|-------------|--------|
| `SPARKLE_EDDSA_PRIVATE_KEY` | Full text of the exported **private** key file (multiline OK) |
| `SPARKLE_EDDSA_PUBLIC_KEY` | Public key string from `generate_keys -p` (for `SUPublicEDKey` when Sparkle SPM lands) |
| `RELEASES_REPO_TOKEN` | Fine-grained PAT with **Contents: Read and write** on **`davidsods/hearth-releases`** only |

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

Beta testers install from the **public** `davidsods/hearth-releases` assets (no GitHub login). `install-dev.sh` uses plain `curl` against `HEARTH_DOWNLOAD_BASE`; `gh` stays optional for developers. See [build-vs-buy.md](./build-vs-buy.md).

## Risks

- Dev-signed / adhoc builds are not for wide distribution; Gatekeeper will block or warn ([RISKS.md](./RISKS.md) #15).
- Unsigned appcast enclosures are rejected by Sparkle’s secure updater — configure EdDSA before enabling Sparkle in the app.
- The public releases repo must **never** contain source trees, secrets, or LICENSE material beyond what is required to describe the binary — see [RISKS.md](./RISKS.md) #59.