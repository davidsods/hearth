# Fresh-Mac first-run test (HEA-29)

One command on David’s Mac (or a clean user account) to exercise the **stranger install path**: full reset, bundled download **without** GitHub CLI on `PATH`, logged checks, then manual Telegram.

Parent issue: [HEA-29](https://linear.app/hearthlist/issue/HEA-29/fresh-mac-first-run-end-to-end-test-download-install-onboard-text).

## Before you run

| Item | Notes |
|------|--------|
| macOS | Apple Silicon, macOS 14+ |
| Network | Wi‑Fi for release zip, Ollama, and model pull |
| Terminal | Full run **wipes** Hearth via `--remove-everything` — do not run on a machine you need left as-is |
| Permissions | Script does **not** open System Settings or click privacy dialogs |

## One command (automated reset + install + checks)

From a Hearth repo checkout (or after cloning):

```bash
~/hearth/scripts/hearth-first-run-check.sh
```

What it does:

1. Writes a timestamped log to `~/.hearth/first-run-check.log` (tokens and chat ids redacted).
2. Records starting state (app, process, LaunchAgent, onboarding flag, receipt — no secrets).
3. Runs `uninstall-dev.sh --remove-everything --yes` (HEA-35).
4. Runs `install-dev.sh` in **bundled** mode with **`gh` removed from `PATH`** (public release URL path).
5. Runs `python -m hearth_daemon --preflight`.
6. Checks menu-bar **Hearth** process and onboarding plist state.
7. Runs `mac-verify-preflight.sh` (same gate as `hearth-mac-verify.sh` step 1).

It does **not** edit `~/Library/Application Support/Hearth/.env`, send Telegram, or run `git reset --hard`.

## After automation — manual steps (required)

1. In **Welcome to Hearth**, paste the BotFather token and complete checklist rows.
2. Tap **Install & start** and wait until onboarding completes (grant permissions yourself if macOS prompts — the script will not click them).
3. Send the **first Telegram message** to your bot and confirm a reply (human-only; proves the real first message path).
4. Re-run post-install checks:

```bash
~/hearth/scripts/hearth-first-run-check.sh --post-install
```

`--post-install` expects onboarding complete, LaunchAgent loaded, and runs `hearth-mac-verify.sh --no-pull --checks-only` (daemon + Ollama, no eval, no Telegram send).

## Expected results

| Step | After full run (before manual UI) | After `--post-install` |
|------|-----------------------------------|-------------------------|
| Log file | `~/.hearth/first-run-check.log` updated | Same log appended |
| `PASS: bundled install without gh` | Yes | N/A (skipped) |
| `PASS: onboarding incomplete` | Yes | N/A |
| `PASS: onboarding completed` | No | Yes |
| LaunchAgent | Skip or “not loaded yet” | `PASS: LaunchAgent loaded` |
| `hearth-mac-verify --checks-only` | Not run | `RESULT: PASS` in log |
| Welcome window | Visible; closes only after you finish onboarding | Closed |

## Dry run (CI / Linux)

```bash
HEARTH_FIRST_RUN_DRY_RUN=1 bash scripts/hearth-first-run-check.sh
bash scripts/hearth-first-run-check.sh --help
```

Dry run prints planned steps and `RESULT: PASS (dry-run)` without touching the Mac install.

## Related docs

- [test-on-your-mac.md](test-on-your-mac.md) — install / uninstall modes
- [TESTING.md](TESTING.md) — `hearth-mac-verify.sh` post-merge path
- [MAC-TEST-SETUP.md](MAC-TEST-SETUP.md) — one-time Mac prep