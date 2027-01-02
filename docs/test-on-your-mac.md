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

- Installs **Ollama** (Homebrew formula if available; starts **`brew services start ollama`** and waits for the API before pulling) and builds a **`hearth-llama3.2`** variant with RAM-tier **`num_ctx`** (see `docs/context-budget.md`). On 8 GB machines use `HEARTH_OLLAMA_BASE_MODEL=llama3.2:1b` or `HEARTH_OLLAMA_SKIP_VARIANT=1`.
- Updates **`install-receipt.json` after each step** (Ollama, model, Python, clone, app) so a partial install can still be uninstalled safely
- Verifies **Python** for the daemon venv (`.python-for-venv` is pinned to **Python 3.13**; on 3.14 or 3.15 it installs `python@3.13` via Homebrew only for the venv — recorded in the install receipt)
- Downloads the latest **Hearth.app** release via `gh`
- Clones **`~/hearth`** (shallow, installer-managed) for the daemon
- Writes **`~/Library/Application Support/Hearth/install-receipt.json`** for a safe uninstall
- Opens Hearth with **dev-test onboarding** (skips iMessage, **Allow any chat** on by default)

**48 GB RAM** — use the default command above (`llama3.2`, not `1b`).

### Uninstall / reset (one script, two modes)

From the **Hearth menu bar**: **Uninstall, keep my data…** or **Remove everything…** (confirmation + plan; no secrets in the dialog).

From Terminal (same script):

```bash
# 1) Uninstall, keep my data — app + LaunchAgent only; keeps hearth.db, prefs, Telegram
gh api repos/davidsods/hearth/contents/scripts/uninstall-dev.sh -H 'Accept: application/vnd.github.raw' | bash -s -- --keep-data --yes

# 2) Remove everything — full wipe (Ollama model only if you pass --remove-ollama-models or agree in the prompt)
gh api repos/davidsods/hearth/contents/scripts/uninstall-dev.sh -H 'Accept: application/vnd.github.raw' | bash -s -- --remove-everything --yes
```

Interactive menu (no flags):

```bash
gh api repos/davidsods/hearth/contents/scripts/uninstall-dev.sh -H 'Accept: application/vnd.github.raw' | bash
```

| Mode | Removed | Kept |
|------|---------|------|
| **`--keep-data`** | `/Applications/Hearth.app`, `~/Library/LaunchAgents/com.hearth.daemon.plist` | `~/Library/Application Support/Hearth` (incl. `data/hearth.db`, `secrets/`, logs, venv, `.env`), **Preferences**, **Caches**, Ollama + models, installer clone |
| **`--remove-everything`** | App, LaunchAgent, **all** Application Support, prefs/caches/saved state, Telegram vault + legacy `~/.hearth` token, Keychain items (best-effort), receipt-tracked **brew** Ollama/python, installer clone when safe | Pre-existing Homebrew tools you had before install; local Ollama model **unless** `--remove-ollama-models` |

Each run prints **PASS/FAIL** lines for expected paths. Output never includes a Telegram token.

**Override flags** (rare):

- `HEARTH_UNINSTALL_REMOVE_CLONE=1` — delete `~/hearth` even with uncommitted work (dangerous; remove-everything only)
- `--remove-ollama-models` — with remove-everything, run `ollama rm` on the receipt model (~2 GB)
- `--plan` — print the removal plan only
- `--purge` — alias for `--remove-everything` (HEA-21 compat)

### Reinstall

After **`--keep-data`**, run **install** again — Telegram and `hearth.db` should still be there. After **`--remove-everything`**, install is a first-run experience (new BotFather paste if you wiped secrets).

### hearth.db backup and restore (optional)

When `HEARTH_NB_BACKUP_ENABLED=1`, hearth-nb copies `nb/hearth.db` each night (and before schema migrations) into `$HEARTH_DATA_DIR/backups/` (on the Mac app install that is `~/Library/Application Support/Hearth/backups/`) via SQLite’s online backup API. The daemon keeps the last seven daily and four weekly files (mode `0600` / `0700`).

Manual commands (from the nb venv, with the same `HEARTH_DATA_DIR` as the LaunchAgent):

```bash
export HEARTH_NB_BACKUP_ENABLED=1
python -m hearth_nb backup          # snapshot now
python -m hearth_nb restore /path/to/hearth-YYYYMMDDTHHMMSSZ.db
```

Both commands require `HEARTH_NB_BACKUP_ENABLED=1`.

Stop `com.hearth.nb-test` or `com.hearth.nb` before restore unless you pass `--force`. Restore verifies `PRAGMA integrity_check`, refuses non-Hearth or newer-schema files, and leaves the previous database as `hearth.db.pre-restore`. `python -m hearth_nb doctor` reports backup count and the latest timestamp (no file contents).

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

## Separate test copy of current main (HEA-669)

Build the newest `origin/main` as **`~/Applications/Hearth Test.app`** without touching `/Applications/Hearth.app` or live LaunchAgents.

1. Use a dedicated, signed-in **standard** (non-admin) macOS account named `hearthtest` (or set `HEARTH_TEST_ACCOUNT`) on an Apple silicon Mac. Do not connect mail, calendar, Telegram or any other service in it.
2. From a checkout of this repo in that account, run:

```bash
scripts/install-current-main-test-app.sh            # qwen4:35b-a3b, needs 48 GB+
scripts/install-current-main-test-app.sh --model NAME   # or HEARTH_TEST_MODEL=NAME
```

The script refuses other accounts before changing anything. It fetches `origin/main`, builds that exact commit in a detached worktree with the same `xcodebuild`, `package-bundled-daemon.sh` and ad hoc `codesign-hearth-app.sh` steps as `macos-build.yml`, and installs the app. The model is written as `HEARTH_OLLAMA_MODEL` in the test account's own `~/Library/Application Support/Hearth/.env`.

A second run for the same commit keeps the one copy and your synthetic data, even while the test app is running. The installer checks the installed executable and signature, shows the installed `source-revision.txt`, and reports `MATCH` or `STALE` against the remote main tip. Quit the test app before replacing it with a newer revision. If you change the model while the app is running, restart it to use the new setting. The installer appends only the model assignment to the original `.env` when the setting changes.

**Built-app smoke and local chat**

1. In the dedicated test account, confirm the installer ends with `MATCH`. Run `open "$HOME/Applications/Hearth Test.app"` and check that the app launches and its chat opens. Skip service connections.
2. With Ollama running locally and the selected model available, keep web research disabled and send `Reply with exactly HEA-669-OK.` in local chat. Confirm you receive `HEA-669-OK` without connecting an account.
3. Keep the app open and run the installer again with the same model. Confirm it reports that the running app's bundle was verified and ends with `MATCH` if main has stayed at the same commit. Check that the chat still contains your test message and reply.

The focused installer tests use a local Git origin and stubbed macOS tools. They check the build, packaging, and signature verification calls and the installed revision on a running-app rerun. The launch and local chat checks above require a built app and local Ollama on the dedicated Mac account.

### Release chat encryption preflight (HEA-831)

Use a fresh, signed-in standard macOS test account with an unlocked Keychain,
full Xcode, and a local Ollama model with cloud features disabled. Use synthetic
data only. Start with no existing Hearth chat data or Hearth chat key in the
account, and leave personal services disconnected.

From a checkout of the revision under test, run the build, packaging and signing
steps used by the macOS build workflow:

```bash
git rev-parse HEAD
build="$(mktemp -d)"
xcodebuild -project HearthApp/Hearth.xcodeproj -scheme Hearth -configuration Release \
  -derivedDataPath "$build" CODE_SIGN_STYLE=Manual CODE_SIGN_IDENTITY=- \
  DEVELOPMENT_TEAM="" CODE_SIGNING_REQUIRED=NO CODE_SIGNING_ALLOWED=YES \
  ONLY_ACTIVE_ARCH=NO build
app="$build/Build/Products/Release/Hearth.app"
bash scripts/package-bundled-daemon.sh "$app"
HEARTH_CODE_SIGN_IDENTITY=- HEARTH_CODE_SIGN_ENTITLEMENTS="$PWD/HearthApp/Hearth/Hearth.entitlements" \
  bash scripts/codesign-hearth-app.sh "$app"
codesign --verify --deep --strict --verbose=2 "$app"
codesign -dv --verbose=4 "$app"
codesign -d --entitlements :- "$app"
```

Stop if any of those commands fail. Before the first launch, set these
preferences in the test account. Marking onboarding complete goes straight to
the normal workspace without saving an onboarding chat first.

```bash
defaults write com.hearth.app hearth.onboarding.completed -bool true
defaults write com.hearth.app hearth.macWorkspace.enabled -bool true
defaults write com.hearth.app hearth.macChatEncryption.enabled -bool true
defaults write com.hearth.app hearth.firstLaunch.model -string qwen4:35b-a3b
open "$app"
```

Use a model already available from local Ollama, changing the model name above
if needed. Keep web research off.

1. In **Hearth Workspace**, choose **New Chat** and send
   `Reply with exactly HEA-831-SYNTHETIC-KEY-CHECK.` Confirm the reply is
   `HEA-831-SYNTHETIC-KEY-CHECK`. Creating the chat and saving it in this
   fresh account exercises creation and use of the real Keychain key.
2. In `~/Library/Application Support/Hearth/workspace-chats/`, check the new
   chat's `local-chat-v3.json`. It should contain a JSON object with
   `version: 1` and a nonempty `combined` field. Search the file for
   `HEA-831-SYNTHETIC-KEY-CHECK`. There should be no match. Record the file's
   checksum with `shasum -a 256`.
3. Quit Hearth completely with **Command-Q**, then run `open "$app"` again.
   Select the same chat and confirm that the original prompt and reply appear.
   Recheck the checksum before sending another message. It should match.
4. Record the revision, macOS version, whether the app could create a key and
   save the sealed transcript, and whether the chat reopened after quit. If
   key access fails, record the step, the exact notice shown in Hearth, the
   signature verification result, signing identity and team, and the signed
   entitlements. If a transcript already exists, record whether its checksum
   stayed the same. Keep key material out of the record.

The native pytest consumes the HEA-831 fixture and checks sealed bytes, reopen
in a separate process, and unchanged saved bytes when its Keychain double
denies access. A passing fixture or reply replay leaves the Release app's
real Keychain result unverified.

---

## Test copy next to Hearth in the same account (HEA-687)

Install the newest `origin/main` as **`~/Applications/Hearth Test.app`** while your normal Hearth keeps running in the same Mac account.

```bash
scripts/install-side-by-side-test-app.sh --launch            # qwen4:35b-a3b, needs 48 GB+
scripts/install-side-by-side-test-app.sh --model NAME        # or HEARTH_TEST_MODEL=NAME
```

The installer reuses HEA-669's build, packaging and ad hoc signing steps. It enables the test launcher at compile time and signs the bundle with its own identifier and preference domain (`com.hearth.app.sidebyside-test`), test key, model setting, and entitlements for App Sandbox and the Ollama network client. It verifies the launcher marker, test key, identifier and bundle signature before replacement and on reuse.

The installer reads the signed launcher entitlements for every architecture in the staged or reused copy. It requires exactly two settings, both enabled as booleans: App Sandbox (`com.apple.security.app-sandbox`) and the outgoing network client used by local Ollama (`com.apple.security.network.client`). Missing, unreadable, malformed, disabled, duplicate or extra entries stop the installer before it replaces or launches the copy. The network entitlement permits outgoing connections. Tests with synthetic fixtures verify the installer gate. Checking that macOS denies access to personal data from the running app requires separate in-app probes.
The test launcher requires both identity stamps to open the local-chat window. It never starts the normal app lifecycle, updater, daemon or connections. Chat uses the existing local Ollama route, which verifies the model and that Ollama cloud is off. Synthetic history stays under `~/Library/Containers/com.hearth.app.sidebyside-test/Data/Library/Application Support/Hearth Test`. The window refuses to load history if the sandbox or data path check fails.
When Xcode is absent (the developer directory is the Command Line Tools), the installer instead downloads the `Hearth-side-by-side-<sha>` artifact with `gh` from a successful `side-by-side-test-build.yml` run in `davidsods/hearth` whose head SHA equals the fetched `origin/main`, checks its revision, and then stamps, signs and verifies isolation locally. Dispatch that workflow on the commit first.
Before replacement the existing test copy is moved aside and restored if the final move fails. The live-data snapshot ignores content changes only in `logs/hearth-daemon.stderr.log`, `data/launchd-snapshot-history.json` and `data/runtime-status.json`, still checks their existence and mode, and fails closed on any symlink inside live data except the Python links under `venv/bin` and `venv-nb/bin`. A mismatch lists only changed relative paths.
The installer stages each build separately and rechecks the destination and running state before replacement. A second run with the same commit and model keeps the existing copy.
The installer compares private digests of the live app, live data and logs, LaunchAgent files, and stable job registration fields after installation and again after launch. It resolves the live data root for each snapshot and stops if it cannot read it or the digests differ. Run while Hearth is idle to avoid log changes. The installer and test window copy, print and store no credentials.

**Verify on a 48 GB+ Mac after Architecture reviews isolation**

1. Run the command above. Confirm both `unchanged` lines and a final `MATCH`.
2. In the test window, open **Debug** and confirm its source revision equals `git rev-parse origin/main`.
3. With Ollama running and `qwen4:35b-a3b` available, send `Reply with exactly HEA-687-OK.` and confirm the reply. Use synthetic text only.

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
| Python / venv errors on 3.14 or 3.15 | Re-run install; it may add `brew install python@3.13` for the venv only |

More: [private-beta-onboarding.md](private-beta-onboarding.md), [RISKS.md](RISKS.md).

---

## Manual path (optional)

See previous sections in git history or install components yourself: Ollama, `gh release download`, `gh repo clone`, Xcode build in [HearthApp/README.md](../HearthApp/README.md).
