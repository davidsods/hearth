# Hearth

**Hearth** is a private, always-on personal AI assistant for an Apple Silicon Mac mini. All model inference stays on-device via [Ollama](https://ollama.com) — no cloud LLM calls.

This repository (`davidsods/hearth`) holds the product code. **M2 (Memory & approvals)** builds on the M1 daemon skeleton: local SQLite memory (thread context + durable preferences), an approval gate for high-impact actions, and deny-by-default Telegram access.

The macOS app (install / onboarding / LaunchAgent) arrives in a later milestone. See `docs/SPEC.md` and `docs/architecture.md`.

## Requirements

- Python 3.11+
- [Ollama](https://ollama.com) running locally with a chat model pulled (default: `llama3.2`)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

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
```

Message your Telegram bot. Hearth replies using the local Ollama model. The daemon uses Telegram **long polling** only — it does not open inbound ports.

### M2 behavior

| Capability | Behavior |
|------------|----------|
| **Thread memory** | Recent chat turns are stored in local SQLite (`HEARTH_DATA_DIR`, default `data/hearth.db`) and fed back as short-term context. |
| **Preferences** | Durable facts (e.g. “My preferred name is David” / agent `save_preference` tool) survive daemon restarts. |
| **Approval gate** | Tools tagged `destructive` / `outbound` / `spend` ask in chat and wait for an explicit **yes** before running. Denial or a non-yes reply does **not** execute. M2 ships a stub outbound-send path (logged, not delivered) so the gate is real and testable. |
| **Telegram allowlist** | **Deny-by-default.** Empty `HEARTH_TELEGRAM_ALLOWED_CHAT_IDS` rejects chats unless `HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true` (local dogfooding only). |

### Environment variables

| Variable | Required | Default | Purpose |
|----------|----------|---------|---------|
| `HEARTH_TELEGRAM_BOT_TOKEN` | yes | — | BotFather token |
| `HEARTH_TELEGRAM_ALLOWED_CHAT_IDS` | recommended | empty (deny) | Comma-separated chat IDs |
| `HEARTH_TELEGRAM_ALLOW_UNRESTRICTED` | no | `false` | If `true`, empty allowlist accepts every chat (dev only) |
| `HEARTH_OLLAMA_BASE_URL` | no | `http://127.0.0.1:11434/v1` | OpenAI-compatible Ollama base |
| `HEARTH_OLLAMA_MODEL` | no | `llama3.2` | Local model name |
| `HEARTH_OLLAMA_API_KEY` | no | `ollama` | Placeholder for the OpenAI client |
| `HEARTH_DATA_DIR` | no | `data` | SQLite memory directory |
| `HEARTH_LOG_LEVEL` | no | `INFO` | Logging level |

If the Telegram token is missing, or Ollama is unreachable, the daemon exits with a clear error (no hang).

### Tests

```bash
pip install -e ".[dev]"
pytest
```

Automated tests cover preference persistence across SQLite restarts, approval-required outbound send, and denial / non-yes (no execute).

## Package layout

| Path | Role |
|------|------|
| `src/hearth_daemon/` | Python package (Hearth runtime daemon) |
| `tests/` | Pytest suite (memory + approvals) |
| `docs/SPEC.md` | Product spec |
| `docs/architecture.md` | Architecture & milestone plan |
| `docs/RISKS.md` | Risks & tech-debt register |
| `hearth-daemon` | Console entry point |

## License

Proprietary — see `LICENSE` and third-party notices in `NOTICE`.
