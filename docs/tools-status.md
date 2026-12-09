# Hearth tool status

Every agent function tool and whether it is offered to the local model. Source of truth: `src/hearth_daemon/tools/catalog.py` (keep this doc in sync).

| Tool | Status | Notes |
|------|--------|--------|
| `save_preference` | real | Durable prefs in SQLite |
| `list_preferences` | real | Read stored prefs |
| `send_outbound_message` | disabled | Beta: no stub outbound delivery; not offered to model |
| `search_local_files` | real | Spotlight on macOS; walk fallback in CI |
| `apply_file_organize_plan` | disabled by default | Approval-gated local file changes |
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

## Everyday compute is not a model tool (HEA-79)

Math, unit conversion, dates, and time zones are handled in `hearth_daemon.everyday` before the model runs. The turn records `tools_invoked = ["everyday"]` as a marker. That name is not registered and is not sent to the model.

HEA-44 already caps each turn at 7 offered tools (`MAX_OFFERED_TOOLS_PER_TURN`) and about 1500 schema tokens. HEA-79 adds **0** tools. `everyday` is a turn marker, not a catalog entry. `tests/test_tool_schema_budget.py` checks that marker is never offered and that plain, web, file, skill, preference, and math prompts stay inside the cap.

Measured with `python scripts/measure_tool_schema_tokens.py` (characters of the OpenAI tool JSON ÷ 4):

| Scenario | Offered tools | Schema tokens |
|----------|---------------|---------------|
| Plain question | 0 | 1 |
| Web research | 2 | 116 |
| File search | 1 | 76 |
| Skills | 3 | 195 |
| Preference | 2 | 98 |

Largest set is 3 tools / 195 tokens, under the 7 / 1500 cap.

## Local notes, people, and recall (HEA-75/76/78)

Notes, people, and past-conversation recall are deterministic turns, not rows in this catalog. They add **0** model tools. Search uses SQLite FTS5 inside `hearth.db`.
