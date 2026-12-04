# Hearth

**Private beta (v0.7)** — a local, always-on personal AI assistant for an Apple Silicon Mac mini. All model inference stays on-device via [Ollama](https://ollama.com); no cloud LLM calls.

| Audience | Start here |
|----------|------------|
| **Private beta testers** | [`docs/private-beta-onboarding.md`](docs/private-beta-onboarding.md) |
| **Mac app (no Terminal)** | [`HearthApp/README.md`](HearthApp/README.md) |
| **Daemon developers** | [Local development](#local-development-daemon-only) below |
| **Product / architecture** | [`docs/SPEC.md`](docs/SPEC.md), [`docs/architecture.md`](docs/architecture.md) |
| **Agents (post-task checklist)** | [`docs/AFTER-EVERY-TASK.md`](docs/AFTER-EVERY-TASK.md) |

**M7 (polish)** adds GitHub Actions pytest CI, opt-in local crash reports, Sparkle appcast + macOS release workflows, beta onboarding docs, and version **0.7.0**. Messaging channels from **M6** (Telegram, iMessage scaffold, WhatsApp Cloud adapter) and the **M5** menu bar app remain the recommended install path.

## Requirements

- **Mac mini (M-series), macOS 14+, 16GB+ RAM** for the product path
- Python 3.11+ (daemon; app manages its own venv)
- [Ollama](https://ollama.com) with a chat model (default: `llama3.2`)
- At least one messaging channel configured (Telegram is the easiest beta path)

## Mac app (recommended)

```bash
cd HearthApp && open Hearth.xcodeproj
```

Run the **Hearth** scheme, complete onboarding, and use the menu bar icon to start/stop the daemon. Details: `HearthApp/README.md`.

## Local development (daemon only)

```bash
git clone https://github.com/davidsods/hearth.git
cd hearth

python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
# Edit .env — channel tokens and allowlists (deny-by-default)

ollama serve          # if not already running
ollama pull llama3.2

hearth-daemon
# health check: hearth-daemon --doctor
# version: hearth-daemon --version   # 0.7.x
```

### Continuous integration

Every pull request and push to `main` runs **pytest** on Ubuntu via [`.github/workflows/ci.yml`](.github/workflows/ci.yml). After merge to `main`, changes under `HearthApp/` run adhoc **xcodebuild** on macOS ([`macos-build.yml`](.github/workflows/macos-build.yml)). Dev-signed beta builds and Sparkle appcast updates use [`macos-app-release.yml`](.github/workflows/macos-app-release.yml) ([`docs/auto-update.md`](docs/auto-update.md)).

### Messaging channels (M6)

| Channel | Docs | Notes |
|---------|------|-------|
| Telegram | (default) | Long-poll; deny-by-default allowlist |
| iMessage | `docs/imessage.md` | macOS only; JSONL inbox + AppleScript send |
| WhatsApp | `docs/whatsapp-setup.md` | Meta Business Cloud API; David sets up credentials + tunnel |

Enable with `HEARTH_CHANNEL_*_ENABLED` in `.env.example`.

### Memory, approvals, tools, skills (M2–M4)

| Area | Docs |
|------|------|
| Thread memory + preferences + approval gate | This README + `docs/SPEC.md` |
| Core tools (files, web; mail/calendar gated) | `docs/macos-integration.md`, `docs/tools-status.md` |
| Skills propose → approve → enable | `docs/skills.md` |

### M7 diagnostics & updates

| Topic | Docs |
|-------|------|
| Opt-in **local** crash reports (no upload) | `docs/crash-reporting.md` |
| Sparkle appcast + GitHub Releases (dev-signed) | `docs/auto-update.md` |
| Beta onboarding checklist | `docs/private-beta-onboarding.md` |

### Environment variables

See [`.env.example`](.env.example) for the full list. Highlights:

| Variable | Default | Purpose |
|----------|---------|---------|
| `HEARTH_CRASH_REPORTING_ENABLED` | `false` | Write redacted crash JSON under `HEARTH_DATA_DIR/crash-reports/` |
| `HEARTH_TELEGRAM_ALLOWED_CHAT_IDS` | empty (deny) | Telegram allowlist |
| `HEARTH_DATA_DIR` | `data` | SQLite + skills + optional crash reports |

### Tests

```bash
pip install -e ".[dev]"
python -m pytest
```

Covers memory, approvals, channels, skills, tools, doctor, and crash reporting redaction.

### Telegram round trips (Mac)

`make roundtrip CASES=smoke` sends the cases in `evals/roundtrip/` to the live Hearth bot
as a **dedicated Telegram user** (Telethon, MIT; optional extra, not part of `Hearth.app`)
and writes a pass-rate table plus a JSON report. Default is 5 repeats per case. The
Telethon session stays in the macOS keychain or in `~/.hearth/` (mode 0600). It is never
committed. One-time setup, exit codes, and the queue-style CLI are in
[`docs/telegram-roundtrip.md`](docs/telegram-roundtrip.md).

```bash
pip install 'hearth-daemon[roundtrip]'
python scripts/telegram_roundtrip.py login   # once, on the Mac; you enter the code
make roundtrip CASES=smoke
```

If no session is saved, the command prints those steps and exits. It does not ask for or
print a bot token.

## Package layout

| Path | Role |
|------|------|
| `src/hearth_daemon/` | Python daemon |
| `tests/` | Pytest suite |
| `docs/` | SPEC, architecture, beta onboarding, RISKS, channels, [`AFTER-EVERY-TASK.md`](docs/AFTER-EVERY-TASK.md), [`LICENSES.md`](docs/LICENSES.md) |
| `HearthApp/` | macOS menu bar app (M5+) |
| `.github/workflows/ci.yml` | PR/push pytest (M7) |

## License

Proprietary — see `LICENSE`, `NOTICE`, and third-party audit [`docs/LICENSES.md`](docs/LICENSES.md).