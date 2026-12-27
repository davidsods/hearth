# GitHub Actions — minute budget

Private repos bill **macOS runners at 10×** wall time. These workflows minimize paid macOS time on pull requests.

## Trigger table

| Event | CI (`ci.yml`) | macOS build (`macos-build.yml`) | Release (`macos-app-release.yml`) |
|--------|----------------|----------------------------------|-----------------------------------|
| **Draft PR** | Skipped | Skipped | — |
| **Docs / markdown only** | Skipped (`paths-ignore`) | Skipped | — |
| **Open PR** (default) | Ubuntu: shellcheck + pytest | **Ubuntu stub** only (same job name) | — |
| **PR + label `build-mac`** | Ubuntu | **macOS** swiftc + xcodebuild | — |
| **PR from `cursor[bot]`** | Ubuntu | **Ubuntu stub** (unless `build-mac`) | — |
| **Push `main`** (app/Swift/macOS workflow paths) | Ubuntu | **macOS** | — |
| **Push `main`** (other paths) | Ubuntu | Ubuntu stub | — |
| **`workflow_dispatch`** (macOS build) | — | **macOS** | — |
| **`workflow_dispatch`** (release) | — | — | **macOS** release |

Tag push **does not** start the release workflow; cut releases with **workflow_dispatch** only.

`concurrency` with **cancel-in-progress** per branch/ref cancels superseded runs.

## Expected billed minutes (approx.)

| Change type | Ubuntu wall | macOS wall | Typical billed total |
|-------------|-------------|------------|----------------------|
| Docs only | — | — | **0** (no workflow) |
| Typical PR (daemon/scripts) | ~4–7 min × 2 jobs | stub ~0.5 min | **~8–14** |
| PR with `build-mac` | ~4–7 min × 2 | ~15–30 min | **~160–310** |
| Push `main` with app changes | ~4–7 min × 2 | ~15–30 min | **~160–310** |
| Manual release dispatch | — | ~15–30 min | **~150–300** |

## Required checks

`scripts/ci-check-sha.sh` expects:

1. **CI** — `install/uninstall scripts (bash -n, shellcheck)`
2. **CI** — `Python tests (pytest)`
3. **CI** — `hearth-nb tests (pytest)`
4. **CI** — `Python dependency licenses (supply chain)`
5. **CI** — `Privacy egress gate (hearth-nb + mock eval)`
6. **macOS build (Hearth.app)** — `Xcode Release build (adhoc)` (real macOS or Ubuntu stub)

Label **`build-mac`** on a PR when you intentionally need a full Xcode build before merge.

See also [TESTING.md](./TESTING.md) and [RISKS.md](./RISKS.md) (#43).