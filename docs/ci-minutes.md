# GitHub Actions — minute budget

Private repos bill **macOS runners at 10×** wall time. These workflows are tuned so most PRs never start a paid macOS job.

## What runs when

| Trigger | CI (`ci.yml`) | macOS build (`macos-build.yml`) |
|--------|----------------|----------------------------------|
| **Draft PR** | Skipped | Skipped |
| **Docs / markdown only** | Skipped (`paths-ignore`) | Skipped |
| **Python / scripts only** | Ubuntu: shellcheck + pytest | Ubuntu skip job only (~30s) |
| **HearthApp / `scripts/tg/` / tg build script / macOS workflows** | Ubuntu (as above) | **macOS**: swiftc tg-tools + `xcodebuild` |
| **push `main`** | Same rules | Same rules |

`concurrency` with **cancel-in-progress** is enabled per branch so a new push cancels an in-flight run.

## Expected billed minutes (approx.)

| PR type | Ubuntu wall | macOS wall | Billed minutes (macOS ×10) | Typical total billed |
|--------|-------------|------------|----------------------------|----------------------|
| Docs only | — | — | 0 | **0** (workflows not triggered) |
| Daemon / scripts / evals | ~4–7 min × 2 jobs | skip job ~0.5 min | 0 | **~8–14** |
| App or Swift tg-tools | ~4–7 min × 2 jobs | ~12–25 min | **~120–250** | **~130–270** |

Release builds (`macos-app-release.yml`, `workflow_dispatch` or tag) are **manual** and always use macOS (~15–30 min wall → **150–300** billed).

## Required checks

`scripts/ci-check-sha.sh` still expects:

1. **CI** — `install/uninstall scripts (bash -n, shellcheck)`
2. **CI** — `Python tests (pytest)`
3. **macOS build (Hearth.app)** — `Xcode Release build (adhoc)` (real build or intentional Ubuntu skip job)

See also [TESTING.md](./TESTING.md) and [RISKS.md](./RISKS.md) (#43 billing / runner capacity).