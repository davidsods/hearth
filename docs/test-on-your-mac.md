# Test Hearth on your MacBook Pro

For the **post-merge one-command verify** (`hearth-mac-verify.sh`), see [TESTING.md](TESTING.md).

Plain-language guide for **non-developers** who want to run the private Hearth beta on a **MacBook Pro** (Apple Silicon / M-series). No Docker, no cloud LLM — the assistant runs on your laptop with [Ollama](https://ollama.com).

> **Laptop vs Mac mini:** Hearth was designed for an always-on home Mac. On a MacBook Pro it works for testing, but **closing the lid or long sleep** pauses the assistant until the Mac is awake again. See [Laptop caveats](#laptop-caveats-sleep-battery) below.

---

## What you need

| Requirement | Details |
|-------------|---------|
| **Mac** | MacBook Pro (or any Apple Silicon Mac), macOS **14 Sonoma** or newer |
| **Chip** | **M-series (Apple Silicon)** required — Intel Macs are not supported in this beta |
| **RAM** | **16 GB** recommended for the default model. **48 GB** (David’s M4 Pro) → default `llama3.2` is fine |
| **Disk** | ~5 GB free (app + Ollama + one model) |
| **Network** | Wi‑Fi for downloading the app, Ollama, and the model; Telegram setup uses the internet — **chat with the bot does not send prompts to a cloud LLM** |
| **GitHub access** | This repo is **private**. You need [GitHub CLI](https://cli.github.com) (`gh`) logged in as **davidsods** with **repo** + **workflow** scope |
| **Apple ID** | Not required for this dev-signed test build |
| **Xcode** | **Not required** for the one-command install (Command Line Tools for `git` are enough) |

This guide’s **fast test loop** uses **Telegram only** — iMessage and WhatsApp are off on this path.

---

## Fast path: install → uninstall → reinstall

### One-time: GitHub CLI

```bash
brew install gh    # skip if already installed
gh auth login      # GitHub.com → HTTPS → login as davidsods
```

### Install (one command)

```bash
gh api repos/davidsods/hearth/contents/scripts/install-dev.sh -H 'Accept: application/vnd.github.raw' | bash
```

What it does:

- Installs **Ollama** (Homebrew formula if available; starts **`brew services start ollama`** and waits for the API before pulling) and pulls **`llama3.2`** by default (override with `HEARTH_OLLAMA_MODEL=llama3.2:1b` on 8 GB machines)
- Updates **`install-receipt.json` after each step** (Ollama, model, Python, clone, app) so a partial install can still be uninstalled safely
- Verifies **Python** for the daemon venv (on **Python 3.14**, may install `python@3.12` via Homebrew only for the venv — recorded in the install receipt)
- Downloads the latest **Hearth.app** release via `gh`
- Clones **`~/hearth`** (shallow, installer-managed) for the daemon
- Writes **`~/Library/Application Support/Hearth/install-receipt.json`** for a safe uninstall
- Opens Hearth with **dev-test onboarding** (skips iMessage, **Allow any chat** on by default)

**48 GB RAM** — use the default command above (`llama3.2`, not `1b`).

### Uninstall (one command, back to normal)

```bash
gh api repos/davidsods/hearth/contents/scripts/uninstall-dev.sh -H 'Accept: application/vnd.github.raw' | bash
```

Removes **only what the install receipt says Hearth added**:

| Usually removed | Usually left alone |
|-----------------|-------------------|
| Hearth.app, Application Support (logs/venv — not Telegram `secrets/`), LaunchAgent, app prefs/caches | **Homebrew**, **`gh`**, **Xcode CLT** |
| Ollama **formula** **if the installer added it** | Ollama you had **before** install; **local model** Hearth pulled (e.g. `llama3.2` — kept for fast reinstall) |
| Installer clone `~/hearth` (if `.hearth-installer-managed`) | Custom `~/hearth` checkouts without the marker (warns) |
| `python@3.12` **if** installer added it for the venv | Your system `python3` |

**Homebrew note:** Install may run `brew install` with `HOMEBREW_NO_AUTO_UPDATE=1`, but Homebrew can still **upgrade dependencies** of `ollama` or `python@3.12`. Uninstall removes only the formulas Hearth added — it does **not** roll back those dependency upgrades.

The script prints a short **removed / left in place** summary.

**Override flags** (rare):

- `HEARTH_UNINSTALL_REMOVE_CLONE=1` — delete `~/hearth` even with uncommitted work (dangerous)
- `HEARTH_UNINSTALL_PURGE=1` or **`--purge`** — remove Application Support **including** the Telegram token, and run **`ollama rm`** on the model from the install receipt (frees ~2 GB)

### Reinstall

Run **uninstall**, then **install** again (same two commands). By default the Telegram bot token is **kept** in Application Support `secrets/` (mode `0600`) and the **Ollama model stays on disk** — install skips `ollama pull` when `ollama list` already shows the model (uninstall prints **`Kept local model … (remove with --purge)`**).

---

## Telegram (only channel on this path)

After install, Hearth opens to onboarding. Manual steps after install:

1. Open **Telegram** → search **@BotFather**
2. Send **`/newbot`** → choose a name → copy the **HTTP API token**
3. In **Hearth** onboarding step **Telegram** → paste the token (**Allow any chat** is already on for solo testing)
4. Click through to **Install & start**
5. In Telegram, open a chat with **your bot** → send **`Hello`**

If the bot does not reply: menu bar **flame** → confirm running → **Open logs**.

**Token storage:** The installer copies any existing token from `.env` or legacy `~/.hearth/telegram-bot-token` into `~/Library/Application Support/Hearth/secrets/telegram-bot-token` before wiping logs/venv. The app and daemon load from that vault, `.env`, or legacy file (in that order). Tokens are **not** stored in `defaults` or install-state JSON.

---

## Onboarding summary (dev-test install)

| Step | What you do |
|------|----------------|
| Welcome | Confirm repo path **`~/hearth`** |
| Ollama | **Check again** → enter model **`llama3.2`** (must match `ollama list`) |
| Telegram | Paste BotFather token (required) |
| Install & start | Creates venv, `.env`, LaunchAgent — look for the **flame** menu bar icon |

**iMessage** and **WhatsApp** steps are skipped on this install path.

First launch: if Gatekeeper blocks Hearth, **Right-click → Open** in Applications.

---

## Laptop caveats (sleep, battery)

| Topic | What to expect |
|-------|----------------|
| **Lid closed / sleep** | Telegram bots get no replies while the Mac sleeps |
| **Battery** | Local AI uses CPU/GPU; plug in for longer sessions |
| **Ollama after reboot** | Open Ollama from Applications if Hearth says unreachable |

---

## Logs and troubleshooting

| What | Where |
|------|--------|
| **Daemon logs** | `~/Library/Application Support/Hearth/logs/` |
| **Install receipt** | `~/Library/Application Support/Hearth/install-receipt.json` |
| **Config** | `~/Library/Application Support/Hearth/.env` |

| Symptom | Try this |
|---------|----------|
| “Ollama is not reachable” | Open Ollama; or `ollama serve` |
| Gatekeeper | Right-click **Open**, or `xattr -cr /Applications/Hearth.app` |
| Telegram silent | Token set? Daemon running? **Allow any chat** on for solo test |
| Python / venv errors on 3.14 | Re-run install; it may add `brew install python@3.12` for the venv only |

More: [private-beta-onboarding.md](private-beta-onboarding.md), [RISKS.md](RISKS.md).

---

## Manual path (optional)

See previous sections in git history or install components yourself: Ollama, `gh release download`, `gh repo clone`, Xcode build in [HearthApp/README.md](../HearthApp/README.md).