# Hearth — Risks & tech debt

Running register of risks, deferred work, and tech debt. Update this file whenever new risks or deferrals appear.

| # | Risk | Impact | Planned milestone / fix | Status |
|---|------|--------|-------------------------|--------|
| 1 | Empty Telegram allowlist (`HEARTH_TELEGRAM_ALLOWED_CHAT_IDS`) lets any chat talk to the bot | Unauthorized users can prompt the local model and see replies | Deny-by-default or require allowlist before production; revisit with channel hardening | Open |
| 2 | Telegram BotFather token conflicts with the **no-API-keys** product principle | Dogfooding path trains users on a secret; hurts one-click / no-keys story | Keep as temporary dogfooding path; revisit by **M5/M6** (app onboarding + messaging channels) | Open |
| 3 | Tight `pydantic-ai==2.77.0` pin | Upgrade churn or breakage when ecosystem moves | Loosen pin after M1 smoke; watch releases | Open |
| 4 | No CI or tests yet | Regressions slip in unnoticed | Add smoke tests + CI early (alongside M2 or sooner) | Open |
| 5 | Single-turn chat, no durable history | Assistant forgets prior turns; weak product demo | **M2** — SQLite memory / session history | Open |
