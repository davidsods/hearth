# Mac test setup (one-time for David)

Use this checklist once per Mac (or after a full purge). Pip’s post-merge run is `scripts/hearth-mac-verify.sh` — no manual clicks during verify.

## Hardware & power

- Mac plugged into **AC power** (verify fails on battery below ~30% when unplugged).
- Lid open, display awake, session **unlocked** (not at loginwindow).
- Prefer a stable network; Ollama and Telegram need outbound HTTPS.

## Repo & app

- `~/hearth` git checkout on `main` (verify runs `git pull --ff-only` unless `--no-pull`).
- **Hearth.app** installed; onboarding completed once so:
  - `~/Library/Application Support/Hearth/venv` exists
  - LaunchAgent `com.hearth.daemon` is loaded
  - `.env` has a valid Telegram bot token (stored under `secrets/`, not pasted into chat)

## Telegram (manual, before verify)

- Telegram Desktop **signed in**.
- Open the **Hearth bot** private chat and leave it focused when you start verify (preflight runs `tg-drive probe` only — no messages sent).
- Chat header must show **Hearth** (OCR check).

## Permissions already granted

Grant these once (verify does **not** click Allow / Open Settings):

| Permission | Why |
|------------|-----|
| Accessibility | `tg-drive` UI automation |
| Automation (Telegram) | Activate Telegram window |
| Screen Recording | OCR on Telegram header + optional notification banners |

If a blocking permission sheet appears (not the informational Background Items banner), preflight exits **11** until you dismiss it manually.

## Optional

- Dismiss **Background Items / App Background Activity** notices when convenient (informational; verify continues).
- Keep another chat or app from covering Telegram at verify start.

## LaunchAgent wrapper

Onboarding from **Hearth.app v0.7.8** (and earlier) still writes `venv/bin/python -m hearth_daemon` into the plist.
After onboarding (or any time before verify), sync from the repo on `main`:

```bash
~/hearth/scripts/hearth-sync-launch-agent.sh
```

`hearth-mac-verify.sh` runs this automatically in step 3. A new **Hearth.app** release (**hearth-v0.7.9**+) bakes the same logic into the app; cut the tag with `macos-app-release.yml` when the app changes land.

## Run verify

```bash
~/hearth/scripts/hearth-mac-verify.sh
```

See [TESTING.md](./TESTING.md) for exit codes, [ci-minutes.md](./ci-minutes.md) for GitHub Actions minute budget, and [test-on-your-mac.md](./test-on-your-mac.md) for full dogfooding.