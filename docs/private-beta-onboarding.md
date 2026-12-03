# Private beta onboarding checklist

Use this list when inviting a trusted tester to run Hearth on a spare Mac mini (Apple Silicon, 16GB+ RAM, macOS 14+).

## Before you invite someone

- [ ] David has a **dev-signed** or **notarized** `Hearth.app` build to share (see `HearthApp/README.md`).
- [ ] Default model fits RAM (**llama3.2** on 8–16 GiB; **gpt-oss:20b** on 24 GiB+ with ~13 GB disk headroom).
- [ ] You know which **messaging channel** the tester will use first (Telegram is easiest).

## Tester machine prep

- [ ] macOS updated (Sonoma 14+).
- [ ] [Ollama](https://ollama.com) installed; `ollama pull <model>` completed.
- [ ] Full Disk Access / Automation permissions understood (`docs/macos-integration.md`) if they use file search or iMessage.

## Install Hearth.app

- [ ] Copy `Hearth.app` to `/Applications` (or run from Xcode for internal team).
- [ ] First launch: **Right-click → Open** if Gatekeeper warns (dev-signed builds).
- [ ] Complete onboarding: repo path (if dev), Ollama model, optional Telegram token.
- [ ] **Install & start** — confirm menu bar flame shows **running**.

## Channel setup

### Telegram (recommended for beta)

- [ ] Tester creates a bot via [@BotFather](https://t.me/BotFather) *or* you provision a shared beta bot.
- [ ] Set `HEARTH_TELEGRAM_ALLOWED_CHAT_IDS` to their chat ID (deny-by-default).
- [ ] Send a test message; receive a reply from the local model.

### iMessage (Mac team only)

- [ ] Read `docs/imessage.md` — JSONL bridge + allowlist handles.
- [ ] Accept Automation permission prompts.

### WhatsApp (optional)

- [ ] David completes Meta Business setup (`docs/whatsapp-setup.md`) — token, phone number ID, verify token, **app secret**, allowlist.
- [ ] HTTPS tunnel to `http://127.0.0.1:8765/webhook` (Cloudflare Tunnel or ngrok; see guide).

## Verify core jobs

- [ ] Ask Hearth to remember a preference; restart daemon; preference still applies.
- [ ] Trigger a **high-impact** action (e.g. stub outbound send) and confirm it waits for **yes**.
- [ ] Run `hearth-daemon --doctor` from Application Support venv if anything fails.

## Optional diagnostics (opt-in)

- [ ] Crash reporting stays **off** unless tester enables `HEARTH_CRASH_REPORTING_ENABLED=true` (`docs/crash-reporting.md`).
- [ ] Logs: `~/Library/Application Support/Hearth/logs/` and menu bar **Open Logs**.

## Feedback loop

- [ ] Tester knows how to reach David (issue tracker, email, or chat).
- [ ] Include Hearth version: menu bar or `hearth-daemon --version` (expect **0.7.x** for M7 beta).
- [ ] Do **not** paste bot tokens or WhatsApp secrets into feedback.

## Known blockers (David only)

- Production **Developer ID signing & notarization**
- GitHub **Pages** toggle for Sparkle appcast + `SPARKLE_EDDSA_*` Action secrets (`docs/auto-update.md`)
- WhatsApp **Meta** credentials and webhook tunnel in production