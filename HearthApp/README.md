# Hearth.app (M5 — Mac app shell)

Native **menu bar** supervisor for `hearth-daemon`: guided onboarding, LaunchAgent install, and status — no Terminal for the happy path.

## Requirements

- macOS 14 (Sonoma) or later on Apple Silicon (M-series)
- Xcode 15+ and Command Line Tools
- [Ollama](https://ollama.com) installed and running (`ollama serve`, model pulled)
- Python 3.11+ at `/usr/bin/python3` (used to create the app-managed venv)

**Signing:** This milestone ships **development-signed** builds only. Production distribution needs David's Apple Developer account (see [Code signing & notarization](#code-signing--notarization)).

## Build & run (development)

1. Clone the repo and open the Xcode project:

   ```bash
   git clone https://github.com/davidsods/hearth.git
   cd hearth/HearthApp
   open Hearth.xcodeproj
   ```

2. In Xcode, select the **Hearth** scheme and **My Mac**, then **Run** (⌘R).

3. On first launch, complete onboarding:
   - Confirm **Hearth repo path** (defaults to the folder two levels above `HearthApp` when running from Xcode).
   - Pick an **Ollama model** name (default `llama3.2`).
   - **Telegram** is optional — skip and add a BotFather token later if you prefer.
   - **iMessage** step explains Full Disk Access (chat.db) and Automation (Messages), opens the correct System Settings panes, verifies both checks, or **Skip iMessage for now**.
   - Click **Install & start** to bootstrap `~/Library/Application Support/Hearth/venv`, write `.env`, and load `com.hearth.daemon` LaunchAgent.

4. Use the menu bar **flame** icon for status, start/stop, logs, and settings.
   To preview local first launch on a fresh profile, pass `-hearth.firstLaunch.enabled YES` in the Xcode scheme. Hearth requires Ollama with cloud features disabled and stores redacted history in `~/Library/Application Support/Hearth/local-chat-v3.json`.

## Mac Settings defaults

| User default | When unset | When explicitly false | Rollout |
|--------------|------------|-----------------------|---------|
| `hearth.macWorkspace.appLock.enabled` | Shows **Lock Hearth with Touch ID** and honors the lock preference | Hides the switch and disables the workspace lock | HEA-828 approved the visible-by-default switch |
| `hearth.macWorkspace.lockOnLaunch` | The switch is off and chat opens without authentication | Chat opens without authentication | Turning the switch on or off requires Mac authentication |
| `hearth.passwordStore.settings.enabled` | Hides **Passwords…** | Hides **Passwords…** | Explicit enablement required |

## What the app manages

| Path | Purpose |
|------|---------|
| `~/Library/Application Support/Hearth/.env` | Daemon configuration (written by onboarding) |
| `~/Library/Application Support/Hearth/data/` | SQLite memory (`HEARTH_DATA_DIR`) |
| `~/Library/Application Support/Hearth/venv/` | Editable `pip install -e` of this repo |
| `~/Library/Application Support/Hearth/logs/` | LaunchAgent stdout/stderr |
| `~/Library/LaunchAgents/com.hearth.daemon.plist` | User LaunchAgent (no root) |

The menu bar polls **`hearth-daemon --status`** (and can still run **`--doctor`**) to show working / starting / needs attention / off with a plain summary.

## Manual LaunchAgent (without the app)

```bash
# After onboarding once, or after copying plist from the app’s Open Logs folder:
launchctl load ~/Library/LaunchAgents/com.hearth.daemon.plist
launchctl unload ~/Library/LaunchAgents/com.hearth.daemon.plist
```

## Code signing & notarization

| Stage | Who | Steps |
|-------|-----|--------|
| **M5 (now)** | Any developer | Xcode → **Signing & Capabilities** → Team = your Apple ID → **Sign to Run Locally**. Gatekeeper may require **Right-click → Open** on first launch. |
| **Production** | **David's Apple Developer Program** membership | 1) Create **Developer ID Application** certificate. 2) Enable Hardened Runtime + entitlements as TCC bridges land. 3) `notarytool submit` + staple. 4) Wire Sparkle via `AutoUpdateController.swift` (`docs/auto-update.md`). |

**Blocker:** CI and cloud agents cannot complete notarization without David's credentials and App Store Connect API key. Do not guess certificate IDs — use Apple Developer portal when ready.

### Entitlements roadmap

Stub `Hearth.entitlements` is minimal. Before shipping Mail/Calendar/Reminders bridges:

- Calendar / Reminders → `com.apple.security.personal-information.calendars` (and Reminders via EventKit usage strings in `Info.plist`)
- Full Disk Access → user-directed in **System Settings** (documented in `docs/macos-integration.md`)
- Apple Events / Mail → tighten when replacing M3 stubs

## Auto-update (Sparkle stub + GitHub appcast)

`Hearth/AutoUpdateController.swift` points at the GitHub Pages appcast (`https://davidsods.github.io/hearth/appcast.xml`) but stays **disabled** (`isEnabled = false`) until Sparkle SPM and EdDSA public key land in `Info.plist`. CI publishes dev-signed ZIPs via [`macos-app-release.yml`](../.github/workflows/macos-app-release.yml). See `docs/auto-update.md` and `docs/RISKS.md` #23.

## Python integration hooks

| Hook | Purpose |
|------|---------|
| `hearth-daemon --doctor` | JSON health report for the Mac app |
| `hearth-daemon --status` | Aggregated menu-bar state (launchd + Ollama + Telegram + heartbeat) |
| `hearth-daemon --version` | Bundle compatibility checks |
| `scripts/hearth-daemon-bootstrap.sh` | Create venv + editable install into Application Support |

Environment file keys match `.env.example` at the repo root.

## Troubleshooting

- **Daemon won't start:** Open **Logs** from the menu; run `~/Library/Application\ Support/Hearth/venv/bin/hearth-daemon --doctor` in Terminal only if needed.
- **Ollama errors:** Ensure `ollama serve` is running and `ollama pull <model>` completed.
- **Telegram denied:** Set `HEARTH_TELEGRAM_ALLOWED_CHAT_IDS` in Settings or enable unrestricted dogfooding (dev only).

See also `docs/macos-integration.md` and `docs/RISKS.md`.
