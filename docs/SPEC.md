# Hearth MVP — Product Spec

Software that turns a spare Mac mini into a private, always-on personal AI assistant (a self-hosted Grok Bot–style product). Everyday, non-technical people are the first audience, so setup must just work, with no terminal.

## Product principles

Approved differentiators vs. OpenClaw, Sentient OS, and Oki Home. These guide every milestone; M1 stays a daemon skeleton and does not expand to ship them yet.

1. **True one-click setup on a Mac mini for non-technical people.** No Docker, terminal, or API keys. Signed installer, guided onboarding, and automatic model download.
2. **Messaging-first with local-only models by default.** Talk to Hearth in iMessage, Telegram, and WhatsApp. No cloud API key; data never leaves the home.
3. **Approval-gated self-improvement with safe defaults.** Learns preferences and proposes new skills/automations, but asks before changing its own behavior or taking risky actions (send, delete, spend). Security is a differentiator vs. OpenClaw: sandbox tools, least-privilege permissions, no exposed ports by default.

## Decided

| Area | Decision |
|------|----------|
| Business | Software only for now; no hardware sales |
| Platform | Apple-silicon (M-series) Mac mini, 16GB+ RAM, macOS. Windows and Linux later |
| Models | Private local models only (Ollama, MLX, or llama.cpp). No cloud LLM calls; data never leaves the machine |
| Day-one jobs | Tight core: email + calendar help, local file search, web research/browsing, reminders |
| Self-improving | Learns preferences, remembers context, discovers new ways to help (memory, reusable skills, routines/automations) |
| Interface | Chat via iMessage, Telegram, and WhatsApp. iMessage native on Mac; Telegram Bot API; WhatsApp approach TBD (see open items) |
| Licensing | Closed source; free for now |
| Stack | Existing open agent framework + local model runner (not built from scratch) |

## Open items (proposed defaults)

| Topic | Proposed default | Rationale |
|-------|------------------|-----------|
| Self-improvement scope | Learn preferences/memory and draft new skills/automations; **behavior changes require user approval** at first | Keeps the product helpful without surprising non-technical users |
| Safety / high-impact actions | Anything that **sends messages, deletes data, or spends money** needs an explicit yes in chat | Clear consent boundary for trust |
| Install | Signed one-click macOS app with auto-updates | Matches “no terminal” audience |
| Remote access | Messaging channels only for MVP | Avoids VPN/tunnel complexity on day one |
| WhatsApp | Prefer **WhatsApp Business Cloud API** for MVP; document unofficial alternatives as deferred | Official API is supportable and App Store–friendly; unofficial clients (Baileys, etc.) risk bans and ToS issues |

## Non-goals (MVP)

- Hardware bundling or retail kits
- Cloud-hosted LLM inference
- Windows / Linux support
- Broad third-party app marketplace
- Voice / phone calling
- Full desktop GUI chat (messaging channels are the primary UI)

## Success criteria (MVP)

1. Non-technical user installs the app, picks a model, links at least one messaging channel, and completes a first conversation without opening Terminal.
2. Core jobs work on-device: email/calendar assist, local file search, web research, reminders.
3. Assistant remembers durable preferences across sessions; proposed new skills/routines require approval.
4. High-impact actions always confirm in chat before executing.
5. No user content or prompts leave the Mac for model inference.
