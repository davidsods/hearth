# macOS integration notes (M3 tools + M5 app shell)

Hearth's daemon runs on a Mac mini and uses **least-privilege** tool adapters. Linux/CI uses stubs and portable fallbacks so pytest can run without Apple frameworks.

## File search

| Platform | Backend | Permission |
|----------|---------|------------|
| macOS | `mdfind` (Spotlight), fallback directory walk | **Full Disk Access** may be required for paths outside the home folder (System Settings → Privacy & Security). |
| Linux / CI | Pure-Python walk under configured roots or cwd | N/A |

Set `HEARTH_FILE_SEARCH_ROOTS` to comma-separated paths to scope search (recommended on shared machines).

## Web research

- `research_web_page` uses HTTPS GET with size limits, no JavaScript, and blocks private/local URLs (SSRF guard). Article text is extracted with trafilatura; the page body is untrusted data and is not sent anywhere except the local model.
- **Network egress:** only this tool (and messaging channels) leave the Mac; **Ollama inference stays on-device**. A long page is shortened to the turn's page budget, and the reply says only the beginning was read.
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

### What macOS can and can't limit (HEA-505)

- **Calendar:** macOS offers write-only access or [full access](https://developer.apple.com/documentation/eventkit/ekauthorizationstatus/fullaccess) to events. We found no per-calendar or per-account permission. Reading events needs full access.
- **Mail:** Hearth reads Mail through Apple Events. The [Automation setting](https://support.apple.com/guide/mac-help/mchl07817563/mac) lets one app control another app. We found no per-account or per-mailbox permission.
- **What Hearth does:** when you connect Calendar or Email, Hearth saves a choice for the whole service. The legacy pickers let you choose one calendar and one mailbox, and Hearth limits its reads to those selections (HEA-508).

## Connections preferences

When the Connections engine is ready, Files, Calendar, Email, Contacts and Apple Notes show Connect by default. An existing macOS grant does not connect a source in Hearth. Opening or refreshing Connections does not request permission. Connect saves your choice after the permission check or folder selection succeeds, and the row then offers Disconnect.

Both Mac preferences default to `true` when unset. Each rollback works independently. Set the preference to `false` and reopen Connections to see the previous controls. Remove the override to restore the default.

| Mac preference | Behavior when set to `false` |
|----------------|-----------------------------|
| `hearth.macWorkspace.connectFiles.enabled` | Files uses Change Folders. Calendar and Email use their legacy selection menus. |
| `hearth.macWorkspace.connectContactsAndNotes.enabled` | Connections hides the Contacts and Apple Notes rows. |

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

## M5 — Hearth.app supervisor

| Piece | Location |
|-------|----------|
| Swift menu bar app | `HearthApp/` (build: `HearthApp/README.md`) |
| LaunchAgent label | `com.hearth.daemon` |
| User config + venv | `~/Library/Application Support/Hearth/` |
| Bootstrap script | `scripts/hearth-daemon-bootstrap.sh` |
| Health check | `hearth-daemon --doctor` (JSON) |

The app writes `.env` under Application Support, bootstraps an editable venv from the repo, and loads a user LaunchAgent — no root, no inbound ports on the daemon.