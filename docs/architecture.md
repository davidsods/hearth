# Hearth MVP — Architecture & Build Plan

## Stack recommendation (proposed defaults)

| Layer | Choice | Why |
|-------|--------|-----|
| Model runner | **Ollama** | Best “just works” path on Apple Silicon; one binary; local OpenAI-compatible API; easy model pulls. MLX stays a later optimization for latency. |
| Agent framework | **PydanticAI** (Python) | Typed tools, clear dependency injection, works with Ollama via OpenAI-compatible endpoint, lighter than LangGraph for a product-shaped assistant. Fallback if needed: LangGraph. |
| App shell | **Swift / SwiftUI** macOS menu-bar + onboarding app | Native installer UX, LaunchAgent management, permissions prompts, auto-update hook. |
| Runtime daemon | **Python** service supervised by the Mac app | Agent loop, tools, channels; app starts/stops/updates it. |
| Memory / preferences | Local **SQLite** + embeddings via Ollama | Durable prefs, session summaries, skill registry; never leaves disk. |
| Skills / automations | Markdown + Python skill packages under a user-writable skills dir | Grok Bot–style reusable skills; new skills staged as drafts until approved. |
| Channels | Adapters behind one `Channel` interface | Telegram first (fastest to ship), then iMessage, then WhatsApp Cloud API. |
| Packaging | Signed `.app` + Sparkle (or similar) auto-update | One-click install for non-technical users. |

**Flagged alternatives:** LangGraph if workflows become heavily stateful/graph-shaped; MLX runner if Ollama latency on 16GB machines proves too high; Electron shell only if Swift packaging blocks progress (prefer native).

## High-level architecture

```
┌─────────────────────────────────────────────────────────┐
│  Hearth.app (SwiftUI)                                   │
│  onboarding · status · permissions · updates · settings │
└───────────────────────────┬─────────────────────────────┘
                            │ supervises
┌───────────────────────────▼─────────────────────────────┐
│  hearth-daemon (Python)                                 │
│  ┌─────────────┐  ┌──────────────┐  ┌────────────────┐  │
│  │ Channel hub │→ │ Agent core   │→ │ Tool runtime   │  │
│  │ TG / iMsg / │  │ PydanticAI   │  │ email, cal,    │  │
│  │ WhatsApp    │  │ + memory     │  │ files, web,    │  │
│  └─────────────┘  │ + approvals  │  │ reminders      │  │
│                   └──────┬───────┘  └────────────────┘  │
│                          │                              │
│                   ┌──────▼───────┐  ┌────────────────┐  │
│                   │ Ollama       │  │ SQLite store   │  │
│                   │ local LLM    │  │ memory/skills  │  │
│                   └──────────────┘  └────────────────┘  │
└─────────────────────────────────────────────────────────┘
```

### Core subsystems

1. **Channel hub** — normalize inbound messages; route replies; map sender → local user profile.
2. **Agent core** — system prompt + memory retrieval + tool calling; confirmation gate for high-impact tools.
3. **Memory** — short-term thread context; long-term preference facts; optional skill drafts awaiting approval.
4. **Tools** — day-one: Mail/Calendar (EventKit / AppleScript or Graph where needed), Spotlight/file search, sandboxed browser/research, local reminders.
5. **Approval gate** — tools tagged `destructive | outbound | spend | behavior` pause and ask in chat before running (skills use `behavior`).
6. **App shell** — install Ollama if missing, pull default model, register LaunchAgent, guide channel linking.

### Messaging notes

| Channel | MVP approach | Tradeoffs |
|---------|--------------|-----------|
| Telegram | Bot API + long polling or webhook via local tunnel later | Easiest; requires BotFather token; good for dogfooding |
| iMessage | Native Mac integration (Messages / private helpers carefully scoped) | Best UX for Apple users; higher engineering and entitlement risk |
| WhatsApp | **Business Cloud API** (proposed) | Official, stable, needs Meta Business setup; not “personal WhatsApp” without a business number. Unofficial multi-device libs are faster to demo but fragile and ToS-risky — defer |

## Milestone plan

Shape **M2+** with the Product principles in `docs/SPEC.md`: one-click setup (no Docker/terminal/API keys), messaging-first local-only models, approval-gated self-improvement, and security defaults (sandbox, least privilege, no exposed ports).

| Milestone | Outcome | Exit criteria |
|-----------|---------|---------------|
| **M1 — Skeleton** | Repo + SPEC + daemon hello-world talking to Ollama; Telegram echo/agent loop | Spec in `docs/SPEC.md`; `hearth-daemon` replies on Telegram via a local model |
| **M2 — Memory & approvals** | SQLite memory; preference learning; confirmation gate; no exposed ports by default | Remembers a stated preference across restarts; refuses outbound send/delete/spend without yes |
| **M3 — Core tools** | Email, calendar, file search, web research, reminders — sandboxed, least-privilege | Each tool has a smoke path and approval tags where needed |
| **M4 — Skills & routines** | Skill package format; draft → approve → enable (behavior changes need yes) | User can approve a proposed skill and invoke it later |
| **M5 — Mac app shell** | Signed one-click app: guided onboarding, auto model download, start daemon (no Docker/terminal/API keys) | Non-technical happy path without Terminal (dev-signed OK) |
| **M6 — iMessage + WhatsApp** | Channel hub; iMessage Mac scaffold; WhatsApp Cloud API webhook adapter | All three channels send/receive through the same agent (`docs/channels.md`) |
| **M7 — Polish** | Auto-update stub, opt-in local crash reports, pytest CI, beta onboarding docs | Ready for closed private beta (v0.7) |

## M1 scope (this run’s build target)

1. Land `docs/SPEC.md` and this architecture doc in the product repo.
2. Scaffold Python package `hearth-daemon` with config, logging, Ollama client check.
3. Minimal PydanticAI (or thin agent wrapper) agent that answers over Telegram Bot API.
4. README with local-dev setup (daemon-only; app comes in M5).
5. Open PR with the above.

## Risks to watch

- **16GB RAM** with a capable local model + browser tool — pick a default mid-size model and document swap budgets.
- **iMessage** automation reliability and App Store / notarization constraints.
- **WhatsApp Cloud API** onboarding friction for consumers (Business portfolio).
- Closed-source product on open frameworks — keep a clear LICENSE and third-party notice file.
