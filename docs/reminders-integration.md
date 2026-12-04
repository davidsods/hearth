# Reminders (HEA-48)

Local reminders live in `hearth.db` (`reminders` table). The macOS Reminders app is optional mirror via **che-ical-mcp**.

## Adapter interface (HEA-51 reuse)

`hearth_daemon.reminders.eventkit_adapter.HearthRemindersBackend` — swap implementations without touching agent tools:

- `NoopRemindersBackend` — DB only (CI/Linux).
- `McpRemindersBackend` — call allow-listed MCP tools (`create_reminder`, `complete_reminder`) through the daemon MCP client, not model-facing wire tools.

Calendar read-only MCP allow-list for HEA-51 should extend the same pattern: internal bridge + narrow allow-list, no extra model tools.

## Vendor che-ical-mcp

```bash
./scripts/vendor-che-ical-mcp.sh vendor/che-ical-mcp
# On Mac (M4 / macOS 26): cd vendor/che-ical-mcp && swift build -c release
```

Pin: set `CHE_ICAL_MCP_COMMIT` before running the vendor script.

## MCP config snippet (Mac)

See `docs/mcp-servers.md`. Example allow-list (reminder tools only):

```json
{
  "servers": [
    {
      "name": "che-ical",
      "command": "/path/to/che-ical-mcp/.build/release/che-ical-mcp",
      "args": [],
      "allowed_tools": ["create_reminder", "list_reminders", "complete_reminder"],
      "side_effect_tools": ["create_reminder", "complete_reminder"],
      "prefix": "reminders"
    }
  ]
}
```

## Try on Mac

```bash
cd ~/path/to/hearth
pip install -e ".[dev]"
export HEARTH_DATA_DIR="$HOME/Library/Application Support/Hearth"
export HEARTH_USER_TIMEZONE="America/Los_Angeles"
python3 -m hearth_daemon.eval --dataset evals/reliability-reminders.yaml --mock --repeat 5 --seed 42
# Telegram (paired chat): remind me at 5 to call mom → list → cancel
```