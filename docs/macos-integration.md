# macOS integration notes (M3 core tools)

Hearth's daemon runs on a Mac mini and uses **least-privilege** tool adapters. Linux/CI uses stubs and portable fallbacks so pytest can run without Apple frameworks.

## File search

| Platform | Backend | Permission |
|----------|---------|------------|
| macOS | `mdfind` (Spotlight), fallback directory walk | **Full Disk Access** may be required for paths outside the home folder (System Settings → Privacy & Security). |
| Linux / CI | Pure-Python walk under configured roots or cwd | N/A |

Set `HEARTH_FILE_SEARCH_ROOTS` to comma-separated paths to scope search (recommended on shared machines).

## Web research

- `research_web_page` uses HTTPS GET with size limits, no JavaScript, and blocks private/local URLs (SSRF guard).
- **Network egress:** only this tool (and messaging channels) leave the Mac; **Ollama inference stays on-device**.
- Disable with `HEARTH_WEB_RESEARCH_ENABLED=false`.

## Email (Mail.app)

| Tool | Approval | macOS |
|------|----------|-------|
| `search_email` | No (read) | Mail automation / entitlements via Hearth.app (M5+) |
| `send_email` | **outbound** yes | Same; M3 records stub sends after approval |

## Calendar (EventKit)

| Tool | Approval | macOS |
|------|----------|-------|
| `list_calendar_events` | No (read) | Calendar permission |
| `create_calendar_event` | **outbound** when `attendees` present; solo events write to stub immediately | Calendar permission |

## Reminders (EventKit)

| Tool | Approval | macOS |
|------|----------|-------|
| `list_reminders` | No (read) | Reminders permission |
| `add_reminder` | No (local only) | Reminders permission for real writes (M5+ app) |

## Smoke checklist on a Mac (manual)

1. Run `pytest` (portable tests).
2. In Telegram chat: ask Hearth to search a known filename under `~/Documents`.
3. Ask for a public https page summary (`research_web_page`).
4. Request `send_email` — confirm **yes** prompt; reply **no** once to verify no send.
5. `add_reminder` — should complete without approval gate.

Stub adapters log intent until the Swift app shell requests TCC prompts in M5.