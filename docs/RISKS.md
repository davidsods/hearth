# Hearth — Risks & tech debt

Running register of risks, deferred work, and tech debt. Update this file whenever new risks or deferrals appear.

| # | Risk | Impact | Planned milestone / fix | Status |
|---|------|--------|-------------------------|--------|
| 1 | Empty Telegram allowlist (`HEARTH_TELEGRAM_ALLOWED_CHAT_IDS`) lets any chat talk to the bot | Unauthorized users can prompt the local model and see replies | **M2**: deny-by-default unless `HEARTH_TELEGRAM_ALLOW_UNRESTRICTED=true` or an explicit allowlist is set | Resolved (M2) |
| 2 | Telegram BotFather token conflicts with the **no-API-keys** product principle | Dogfooding path trains users on a secret; hurts one-click / no-keys story | Keep as temporary dogfooding path; revisit by **M5/M6** (app onboarding + messaging channels) | Open |
| 3 | Tight `pydantic-ai==2.77.0` pin | Upgrade churn or breakage when ecosystem moves | Loosen pin after M1 smoke; watch releases | Open |
| 4 | No CI or tests yet | Regressions slip in unnoticed | **M2** pytest; **M5** adds GitHub Actions `ci.yml` (Python only — no Xcode on Linux runners) | Partially resolved (M5 CI) |
| 5 | Single-turn chat, no durable history | Assistant forgets prior turns; weak product demo | **M2** — SQLite thread messages + preference facts | Resolved (M2) |
| 6 | Outbound send is a stub (logged, not delivered) | Cannot actually message third parties yet; easy to over-trust demos | **M3+** real channel/email send tools still behind the same approval gate | Open (deferred by design) |
| 7 | Preference learning still partly heuristic + model tool-calling | Model may miss `save_preference`; narrow regex only catches clear phrasings | Improve extraction / always-on memory writes beyond regex; keep gate + SQLite as source of truth | Partially resolved (M4 skills registry; prefs still heuristic) |
| 8 | Approval yes/no parser is English keyword–based | Non-English or ambiguous confirmations may not unlock a pending action (safe: still no auto-run) | Broader NLU or button UX in later channel polish (**M6/M7**) | Open |
| 9 | Web research tool performs outbound HTTP | Page content leaves sites (not LLM prompts); mis-fetch could leak assistant context in URLs | Keep SSRF/size limits; document in README; optional disable via env | Open (mitigated M3) |
| 10 | Mail / Calendar / Reminders are stubs without EventKit/Mail bridges | Demo may look capable before TCC permissions exist | **M5** app shell + usage strings; real EventKit/Mail bridges **M6** | Partially resolved (M5 shell) |
| 11 | Spotlight search may need Full Disk Access for some paths | File search misses files outside granted volumes | Document in `docs/macos-integration.md`; scoped roots via env | Open |
| 12 | `mdfind` subprocess on macOS | Rare timeout/hang on huge indexes | Timeout + walk fallback | Open (mitigated M3) |
| 13 | Skill proposals trust agent-authored instructions | Approved skills change assistant behavior; malicious or sloppy playbooks could mislead users | Draft → yes → enable gate; skills dir under user data; review in chat before yes | Open (mitigated M4) |
| 14 | No skill signing or sandbox beyond Markdown playbooks | Enabled skills are instructions, not isolated code — future Python hooks need tighter sandbox | Keep M4 Markdown-only; sign/review in **M5+** if code hooks land | Open |
| 15 | **Developer ID signing & notarization** require David's Apple Developer credentials | Cannot ship one-click installer outside the team without notarized `.app` | **M5** dev-signed scaffold landed; production path documented in `HearthApp/README.md` — **blocked on David** for certs + notarytool | Open (M5 scaffold) |
| 16 | LaunchAgent + editable `pip install -e` from repo path | Broken installs if repo moves; non-technical users shouldn't depend on a git checkout forever | **M5** uses Application Support venv; **M7** bundle wheel/frozen daemon inside `.app` | Open |
| 17 | Menu bar app not built in CI (Linux agents) | Swift compile regressions only caught on Mac | Manual Xcode build on Mac mini; add macOS CI worker when available | Open (M5) |
| 18 | Telegram token still required for daemon start | Skipping onboarding leaves agent off until token added | Copy in app explains optional deferral; future channels reduce BotFather friction (**M6**) | Partially resolved (M6 multi-channel; Telegram optional when others enabled) |
| 19 | **iMessage** has no public Bot API; AppleScript / IMCore paths are fragile | Inbound capture may miss messages; App Store policy unclear | M6 JSONL bridge + Automation docs; **blocked on David** for entitlements / distribution choice | Open (M6 scaffold) |
| 20 | **WhatsApp Cloud API** needs Meta Business + paid conversations + webhook tunnel | David cannot complete onboarding in CI; consumers face Business setup friction | Documented in `docs/whatsapp-setup.md`; loopback webhook + allowlist; **blocked on David** for Meta credentials | Open (M6 adapter) |
| 21 | WhatsApp loopback webhook still needs egress tunnel in production | Inbound WA messages won't arrive without David-run tunnel | Default 127.0.0.1; document Cloudflare/ngrok; no auto-tunnel in MVP | Open |
| 22 | Multi-channel `chat_id` namespaces | Telegram bare ids vs prefixed iMsg/WA threads | Documented in `docs/channels.md`; Telegram backward compatible | Resolved (M6) |
