# Test Hearth on your MacBook Pro

Plain-language guide for **non-developers** who want to run the private Hearth beta on a **MacBook Pro** (Apple Silicon / M-series). No Docker, no cloud LLM — the assistant runs on your laptop with [Ollama](https://ollama.com).

> **Laptop vs Mac mini:** Hearth was designed for an always-on home Mac. On a MacBook Pro it works for testing, but **closing the lid or long sleep** pauses the assistant until the Mac is awake again. See [Laptop caveats](#laptop-caveats-sleep-battery) below.

---

## What you need

| Requirement | Details |
|-------------|---------|
| **Mac** | MacBook Pro (or any Apple Silicon Mac), macOS **14 Sonoma** or newer |
| **Chip** | **M-series (Apple Silicon)** required — Intel Macs are not supported in this beta |
| **RAM** | **16 GB** recommended for the default model. **8 GB** can work with a smaller model (see [Ollama model](#ollama--ai-model-on-your-mac)) |
| **Disk** | ~5 GB free (app + Ollama + one model) |
| **Network** | Wi‑Fi for downloading the app, Ollama, and the model; Telegram setup uses the internet — **chat with the bot does not send prompts to a cloud LLM** |
| **GitHub access** | This repo is **private**. You need [GitHub CLI](https://cli.github.com) (`gh`) logged in, or a read token — see [Fast path](#fast-path-one-command-recommended) |
| **Apple ID** | Not required for this dev-signed test build |
| **Xcode** | **Not required** if you use the [one-command installer](../scripts/install-dev.sh) or a [GitHub Release](#get-hearthapp) zip |

Optional: a **Telegram** account (easiest way to talk to Hearth — see [Telegram first](#telegram-easiest-first-channel)).

---

## Fast path: one command (recommended)

The Hearth repo is **private**, so `curl` against `raw.githubusercontent.com` returns **404** unless you use a authenticated GitHub path. Use **Homebrew** to install `gh`, log in once, then run the installer.

**One-time setup** (skip if `gh auth status` already succeeds):

```bash
brew install gh
gh auth login
```

If **Homebrew is not installed**, install it from [https://brew.sh](https://brew.sh), then run the commands above. Without Homebrew you can still [install Ollama manually](#1-install-ollama-and-pull-a-model) and use the [Xcode build fallback](#xcode-build-fallback-developers-only); the one-command script expects `gh` for release and clone.

**Install Hearth** — paste into **Terminal** (`Applications → Utilities → Terminal`):

```bash
gh api repos/davidsods/hearth/contents/scripts/install-dev.sh -H 'Accept: application/vnd.github.raw' | bash
```

That script checks your Mac, installs Ollama (Homebrew or [official download](https://ollama.com/download)), downloads the model, fetches the latest **Hearth.app** release via `gh`, clones the private repo for the daemon, installs the app to `/Applications`, and opens it. When it finishes, it prints what to do next in the Hearth onboarding window.

**8 GB RAM** Macs — smaller model (env prefix still works):

```bash
HEARTH_OLLAMA_MODEL=llama3.2:1b gh api repos/davidsods/hearth/contents/scripts/install-dev.sh -H 'Accept: application/vnd.github.raw' | bash
```

**Alternative auth:** set `GITHUB_TOKEN` to a token with **repo** read access before running the same `gh api … | bash` command (the script uses it for release download if `gh` is unavailable).

---

## Manual path (step by step)

### 1. Install Ollama and pull a model

1. Download **Ollama for Mac** from [https://ollama.com/download](https://ollama.com/download) and open the installer.
2. When Ollama finishes, it usually runs in the menu bar. If not, open **Terminal** and run:

   ```bash
   ollama serve
   ```

   Leave that window open only if Ollama did not start automatically; most installs start Ollama for you.

3. Pull a chat model (pick one):

   | Model | Approx. download | Best for |
   |-------|------------------|----------|
   | `llama3.2` (default) | ~2.0 GB | 16 GB RAM, general testing |
   | `llama3.2:1b` | ~1.3 GB | **8 GB RAM** MacBook Pro |

   ```bash
   ollama pull llama3.2
   ```

   Or for 8 GB RAM:

   ```bash
   ollama pull llama3.2:1b
   ```

4. Quick check:

   ```bash
   ollama list
   ```

   You should see the model name you pulled.

### 2. Get Hearth.app

**Preferred:** latest build from **GitHub Releases** (requires GitHub login for this private repo).

1. After `gh auth login`, in Terminal:

   ```bash
   gh release download --repo davidsods/hearth --pattern 'Hearth-*.zip' --dir ~/Downloads
   ```

   Or open [https://github.com/davidsods/hearth/releases/latest](https://github.com/davidsods/hearth/releases/latest) in a browser while signed in.
2. Under **Assets**, download **`Hearth-*.zip`** (version matches the release title).
3. Double-click the zip to expand it, then drag **Hearth.app** into **Applications**.

**If there is no release yet:** ask the team to publish one, or use the [Xcode build fallback](#xcode-build-fallback-developers-only) below.

### 3. Open the app (Gatekeeper)

This build is **dev-signed**, not notarized. The first time macOS may say the app is from an unidentified developer.

**Do this:**

1. In **Finder**, go to **Applications**.
2. **Right-click (or Control-click) Hearth** → **Open**.
3. Click **Open** in the dialog.

**Alternative (Terminal):**

```bash
xattr -cr /Applications/Hearth.app
open -a Hearth
```

You only need the extra Gatekeeper step on first launch.

### 4. Clone the Hearth code (one-time, for the background daemon)

The menu bar app installs a small Python **daemon** from a copy of the project on disk (private beta limitation — not a separate installer yet).

In Terminal (with `gh auth login` for the private repo):

```bash
gh repo clone davidsods/hearth ~/hearth
```

Or: `git clone https://github.com/davidsods/hearth.git ~/hearth` after `gh auth login` (Git credential helper).

If you do not have `git`, install **Xcode Command Line Tools** when macOS prompts you, or run `xcode-select --install`.

The installer script clones to `~/hearth` for you; you can skip this if you used the one-command install.

### 5. Onboarding in Hearth

When Hearth opens, walk through the steps:

1. **Welcome** — Confirm **Hearth repo path** is `~/hearth` (or wherever you cloned the repo).
2. **Ollama** — Click **Check again** until you see Ollama is reachable. Enter the **model name** exactly as in `ollama list` (e.g. `llama3.2` or `llama3.2:1b`).
3. **Telegram** — Easiest first channel; see [Telegram first](#telegram-easiest-first-channel). You can skip and add a token later in Settings, but the daemon stays off until at least one channel is configured.
4. **iMessage** — Optional. Either complete **Verify permissions** (Full Disk Access + Automation for Messages) or choose **Skip iMessage for now**.
5. **Install & start** — Creates `~/Library/Application Support/Hearth/`, installs the daemon, and starts it.

Look for the **flame** icon in the menu bar. Green/running means the assistant is up.

---

## Telegram (easiest first channel)

1. In the Telegram app, search for **@BotFather**.
2. Send `/newbot` and follow the prompts; copy the **HTTP API token**.
3. In Hearth onboarding (or **Settings** later), paste the token.
4. For solo testing on your own Mac, turn on **Allow any chat (local dogfooding only)** — convenient for beta, not for a shared machine.
5. In Telegram, open a chat with **your new bot** and send `Hello`.

If the bot does not reply: menu bar **flame** → confirm running → **Open logs**, and see [Troubleshooting](#troubleshooting).

---

## iMessage permission step (optional)

Skip this for your first test unless you specifically want iMessage.

If you continue:

1. Hearth opens **System Settings** panes for you.
2. **Full Disk Access** — enable **Hearth** (needed to read Messages database for inbound texts).
3. **Automation** — enable **Hearth → Messages** (needed to send replies).
4. Click **Verify permissions** until both checks pass, or **Skip iMessage for now**.

Details: [imessage.md](imessage.md).

---

## Xcode build fallback (developers only)

Use this only if Releases are missing or you are changing the app source.

1. Install **Xcode** from the Mac App Store.
2. Clone the repo and open the project:

   ```bash
   git clone https://github.com/davidsods/hearth.git
   cd hearth/HearthApp
   open Hearth.xcodeproj
   ```

3. Select scheme **Hearth**, destination **My Mac**, press **Run** (⌘R).
4. Complete onboarding with repo path pointing at your clone (parent folder that contains `src/hearth_daemon`).

See [HearthApp/README.md](../HearthApp/README.md).

---

## Laptop caveats (sleep, battery)

| Topic | What to expect |
|-------|----------------|
| **Lid closed / sleep** | macOS suspends apps. Hearth and Ollama stop until you wake the Mac. Telegram bots will not get replies while asleep. |
| **Battery** | Local AI uses CPU/GPU; expect fan noise and faster battery drain while chatting. Plug in for longer sessions. |
| **Always-on** | Product vision is a home Mac mini that stays on 24/7. A MacBook Pro is fine for **your testing**, not for production “always there” use. |
| **Ollama after reboot** | Ollama usually starts at login; if Hearth says Ollama is unreachable, open the Ollama app or run `ollama serve`. |

---

## Stop, uninstall, or start over

### Stop the assistant (keep the app)

- Menu bar **flame** → **Stop**, or quit Hearth from the menu bar.

### Unload the background daemon (Terminal)

```bash
launchctl unload ~/Library/LaunchAgents/com.hearth.daemon.plist 2>/dev/null || true
```

### Remove Hearth completely

```bash
launchctl unload ~/Library/LaunchAgents/com.hearth.daemon.plist 2>/dev/null || true
rm -f ~/Library/LaunchAgents/com.hearth.daemon.plist
rm -rf ~/Library/Application\ Support/Hearth
rm -rf /Applications/Hearth.app
# Optional: remove test clone and Ollama models
# rm -rf ~/hearth
# ollama rm llama3.2
```

Ollama itself is uninstalled from **Applications** or via `brew uninstall ollama` if you installed with Homebrew.

---

## Logs and crash reports

| What | Where |
|------|--------|
| **Daemon logs** | `~/Library/Application Support/Hearth/logs/` (`hearth-daemon.stdout.log`, `hearth-daemon.stderr.log`) |
| **Open from app** | Menu bar **flame** → **Open logs folder** |
| **Crash reports (opt-in)** | Off by default. If enabled, JSON files under `~/Library/Application Support/Hearth/data/crash-reports/` — see [crash-reporting.md](crash-reporting.md) |
| **Config** | `~/Library/Application Support/Hearth/.env` |

When sending feedback to David, mention the Hearth version from the menu bar or run:

```bash
~/Library/Application\ Support/Hearth/venv/bin/hearth-daemon --version
```

**Do not** paste Telegram bot tokens or other secrets into feedback.

---

## Troubleshooting

| Symptom | Try this |
|---------|----------|
| “Ollama is not reachable” | Open Ollama from Applications; or Terminal: `ollama serve` |
| Gatekeeper blocks open | Right-click → **Open**, or `xattr -cr /Applications/Hearth.app` |
| Daemon won’t start | Menu bar → **Open logs**; check repo path in Settings points at `~/hearth` with `src/hearth_daemon` inside |
| Telegram silent | Token set? **Allow any chat** for solo test, or set your chat ID; daemon must be running |
| Slow on 8 GB RAM | Use `llama3.2:1b`, close other apps, keep Mac awake |
| After sleep, no replies | Wake Mac, confirm flame icon shows running, message again |

More: [private-beta-onboarding.md](private-beta-onboarding.md), [HearthApp/README.md](../HearthApp/README.md), [RISKS.md](RISKS.md).