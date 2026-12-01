# Hearth

**Hearth** is a private, always-on personal AI assistant for an Apple Silicon Mac mini. All model inference stays on-device via [Ollama](https://ollama.com) — no cloud LLM calls.

This repository (`davidsods/hearth`) holds the product code. **M6 (iMessage + WhatsApp)** adds a channel hub with Telegram, iMessage (Mac scaffold), and WhatsApp Business Cloud API adapters. **M5 (Mac app shell)** adds `HearthApp/` — a menu bar supervisor with guided onboarding and LaunchAgent install.

See `HearthApp/README.md` for building on a Mac (dev-signed). See `docs/SPEC.md` and `docs/architecture.md`.

## Requirements

- Python 3.11+
- [Ollama](https://ollama.com) running locally with a chat model pulled (default: `llama3.2`)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

## Mac app (M5)

On a Mac with Xcode 15+:

```bash
cd HearthApp && open Hearth.xcodeproj
```

Run the **Hearth** scheme, complete onboarding, and use the menu bar icon to start/stop the daemon. Details: `HearthApp/README.md`.

## Local development (daemon only)

```bash
git clone git@github.com:davidsods/hearth.git
cd hearth

python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
# Edit .env — set HEARTH_TELEGRAM_BOT_TOKEN
# Set HEARTH_TELEGRAM_ALLOWED_CHAT_IDS to your chat id (deny-by-default),
# or for solo dogfooding only: HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true

# In another terminal on the Mac mini:
ollama serve          # if not already running
ollama pull llama3.2

hearth-daemon
# equivalent: python -m hearth_daemon
# health check: hearth-daemon --doctor
```

Message your Telegram bot (default channel). Hearth replies using the local Ollama model. Telegram uses **long polling** only (no inbound port). Optional WhatsApp webhook binds to loopback — see `docs/channels.md`.

### M6 messaging channels

| Channel | Docs | Notes |
|---------|------|-------|
| Telegram | (default) | Long-poll; deny-by-default allowlist |
| iMessage | `docs/imessage.md` | macOS only; JSONL inbox + AppleScript send |
| WhatsApp | `docs/whatsapp-setup.md` | Meta Business Cloud API; **David** sets up credentials + tunnel |

Enable with `HEARTH_CHANNEL_*_ENABLED` flags in `.env.example`.

### M2 behavior

| Capability | Behavior |
|------------|----------|
| **Thread memory** | Recent chat turns are stored in local SQLite (`HEARTH_DATA_DIR`, default `data/hearth.db`) and fed back as short-term context. |
| **Preferences** | Durable facts (e.g. “My preferred name is David” / agent `save_preference` tool) survive daemon restarts. |
| **Approval gate** | Tools tagged `destructive` / `outbound` / `spend` ask in chat and wait for an explicit **yes** before running. Denial or a non-yes reply does **not** execute. M2 ships a stub outbound-send path (logged, not delivered) so the gate is real and testable. |
| **Telegram allowlist** | **Deny-by-default.** Empty `HEARTH_TELEGRAM_ALLOWED_CHAT_IDS` rejects chats unless `HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true` (local dogfooding only). |

### M3 core tools

| Tool | Risk / approval | Notes |
|------|-----------------|-------|
| **File search** | Read-only | Spotlight (`mdfind`) on macOS; walk fallback in CI. Optional `HEARTH_FILE_SEARCH_ROOTS`. |
| **Web research** | Sandboxed HTTP | Public URLs only; private IPs blocked; toggle `HEARTH_WEB_RESEARCH_ENABLED`. |
| **Email search** | Read-only stub | Real Mail.app bridge + permissions in Mac app (M5+). |
| **Send email** | **outbound** approval | Stub executor after yes (same gate pattern as M2). |
| **Calendar list** | Read-only stub | EventKit permission on Mac. |
| **Create calendar event** | **outbound** if attendees | Solo events use stub write without invite approval. |
| **Reminders** | Local add / list | EventKit on Mac; no approval for personal reminders. |

macOS permission details: `docs/macos-integration.md`.

### M4 skills & routines

| Capability | Behavior |
|------------|----------|
| **Skill packages** | Enabled skills live under `HEARTH_DATA_DIR/skills/<id>/` as `manifest.json` + `SKILL.md`. See `docs/skills.md` and repo example `skill_packages/daily-check-in/`. |
| **Registry** | Skill metadata and status (`draft` / `enabled`) in SQLite alongside memory. |
| **Propose → approve → enable** | Agent `propose_skill` creates a draft and parks behind the approval gate (`behavior` impact). User **yes** writes the package and enables the skill. |
| **Invoke later** | `invoke_skill` returns the enabled playbook so the agent can run the routine on demand. |

### Environment variables

| Variable | Required | Default | Purpose |
|----------|----------|---------|---------|
| `HEARTH_CHANNEL_TELEGRAM_ENABLED` | no | `true` | Enable Telegram adapter |
| `HEARTH_CHANNEL_IMESSAGE_ENABLED` | no | `false` | Enable iMessage (Mac) |
| `HEARTH_CHANNEL_WHATSAPP_ENABLED` | no | `false` | Enable WhatsApp Cloud API |
| `HEARTH_TELEGRAM_BOT_TOKEN` | when Telegram on | — | BotFather token |
| `HEARTH_TELEGRAM_ALLOWED_CHAT_IDS` | recommended | empty (deny) | Comma-separated chat IDs |
| `HEARTH_TELEGRAM_ALLOW_UNRESTRICTED` | no | `false` | If `true`, empty allowlist accepts every chat (dev only) |
| `HEARTH_OLLAMA_BASE_URL` | no | `http://127.0.0.1:11434/v1` | OpenAI-compatible Ollama base |
| `HEARTH_OLLAMA_MODEL` | no | `llama3.2` | Local model name |
| `HEARTH_OLLAMA_API_KEY` | no | `ollama` | Placeholder for the OpenAI client |
| `HEARTH_DATA_DIR` | no | `data` | SQLite memory directory |
| `HEARTH_LOG_LEVEL` | no | `INFO` | Logging level |
| `HEARTH_FILE_SEARCH_ROOTS` | no | empty (platform default) | Comma-separated search roots |
| `HEARTH_WEB_RESEARCH_ENABLED` | no | `true` | Allow sandboxed web fetch tool |
| `HEARTH_WEB_RESEARCH_MAX_BYTES` | no | `512000` | Max download size per fetch |

If no channels are enabled, required credentials are missing, or Ollama is unreachable, the daemon exits with a clear error (no hang).

### Tests

```bash
pip install -e ".[dev]"
pytest
```

Automated tests cover memory, approvals, skills lifecycle, file search (portable walk), web research policy/fetch, and tool approval smoke paths. See `docs/macos-integration.md` for Mac permissions and manual smoke steps.

## Package layout

| Path | Role |
|------|------|
| `src/hearth_daemon/` | Python package (Hearth runtime daemon) |
| `tests/` | Pytest suite (memory + approvals) |
| `docs/SPEC.md` | Product spec |
| `docs/architecture.md` | Architecture & milestone plan |
| `docs/RISKS.md` | Risks & tech-debt register |
| `docs/skills.md` | Skill package format & lifecycle |
| `docs/channels.md` | Channel hub (M6) |
| `docs/imessage.md` | iMessage Mac integration |
| `docs/whatsapp-setup.md` | WhatsApp Business setup (David) |
| `skill_packages/` | Example skill packages (not auto-installed) |
| `HearthApp/` | macOS menu bar app + Xcode project (M5) |
| `scripts/` | Daemon bootstrap for the Mac app |
| `hearth-daemon` | Console entry point |

## License

Proprietary — see `LICENSE` and third-party notices in `NOTICE`.
