# Hearth

**Hearth** is a private, always-on personal AI assistant for an Apple Silicon Mac mini. All model inference stays on-device via [Ollama](https://ollama.com) — no cloud LLM calls.

This repository (`davidsods/hearth`) holds the product code. Milestone 1 ships the **daemon skeleton**: config, Ollama health check, a minimal [PydanticAI](https://ai.pydantic.dev) agent, and a Telegram Bot API long-polling loop.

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
pip install -e .

cp .env.example .env
# Edit .env — set HEARTH_TELEGRAM_BOT_TOKEN (and optionally allowed chat IDs / model)

# In another terminal on the Mac mini:
ollama serve          # if not already running
ollama pull llama3.2

hearth-daemon
# equivalent: python -m hearth_daemon
```

Message your Telegram bot. Hearth replies using the local Ollama model.

### Environment variables

| Variable | Required | Default | Purpose |
|----------|----------|---------|---------|
| `HEARTH_TELEGRAM_BOT_TOKEN` | yes | — | BotFather token |
| `HEARTH_TELEGRAM_ALLOWED_CHAT_IDS` | no | empty (allow all) | Comma-separated chat IDs |
| `HEARTH_OLLAMA_BASE_URL` | no | `http://127.0.0.1:11434/v1` | OpenAI-compatible Ollama base |
| `HEARTH_OLLAMA_MODEL` | no | `llama3.2` | Local model name |
| `HEARTH_OLLAMA_API_KEY` | no | `ollama` | Placeholder for the OpenAI client |
| `HEARTH_LOG_LEVEL` | no | `INFO` | Logging level |

If the Telegram token is missing, or Ollama is unreachable, the daemon exits with a clear error (no hang).

## Package layout

| Path | Role |
|------|------|
| `src/hearth_daemon/` | Python package (Hearth runtime daemon) |
| `docs/SPEC.md` | Product spec |
| `docs/architecture.md` | Architecture & milestone plan |
| `hearth-daemon` | Console entry point |

## License

Proprietary — see `LICENSE` and third-party notices in `NOTICE`.
