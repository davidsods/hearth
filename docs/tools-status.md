# Hearth tool status

Every agent function tool and whether it is offered to the local model. Source of truth: `src/hearth_daemon/tools/catalog.py` (keep this doc in sync).

| Tool | Status | Notes |
|------|--------|--------|
| `save_preference` | real | Durable prefs in SQLite |
| `list_preferences` | real | Read stored prefs |
| `send_outbound_message` | disabled | Beta: no stub outbound delivery; not offered to model |
| `search_local_files` | real | Spotlight on macOS; walk fallback in CI |
| `search_web` | real | When `HEARTH_WEB_RESEARCH_ENABLED`. Production tries **ddgs** (MIT) first; HTML scrapers are the fallback. No extra tool. |
| `research_web_page` | real | Fetch public https pages. Article text via **trafilatura** (Apache-2.0); tag stripper only if that returns nothing. Answers cite title and URL. |
| `search_email` | stub | Placeholder Mail search until bridge |
| `send_email` | stub | Gate only; not offered until Mail send is real |
| `list_calendar_events` | stub | Placeholder until EventKit |
| `create_calendar_event` | stub | Placeholder until EventKit |
| `list_reminders` | stub | Placeholder until Reminders bridge |
| `add_reminder` | stub | Logs intent only; not offered |
| `propose_skill` | real | Draft + approval (behavior) |
| `list_skills` | real | Registry listing |
| `invoke_skill` | real | Enabled skill playbook |

If someone asks for mail, calendar, reminders, or messaging a third party, Hearth should answer in plain language that it cannot do that yet (no tool call, no fake confirmation).