# Crash & error reporting (M7)

Hearth defaults to **no remote telemetry**. Model prompts and message content never leave your Mac for inference.

For private beta debugging, you can enable **local-only** crash reports written under your data directory. Nothing is uploaded automatically.

## Enable (opt-in)

In `~/Library/Application Support/Hearth/.env` or repo `.env`:

```bash
HEARTH_CRASH_REPORTING_ENABLED=true
# Optional: keep the newest N reports (default 20)
HEARTH_CRASH_REPORTING_MAX_FILES=20
```

Restart the daemon (or use the menu bar **Stop / Start**).

## What gets written

| Field | Contents |
|-------|----------|
| Timestamp, daemon version | Identifies build |
| Exception type + message | Redacted (tokens, emails, phone numbers masked) |
| Traceback | File paths may appear; secrets redacted |
| Origin | e.g. `daemon.main`, `asyncio`, `sys.excepthook` |

Reports are JSON files in:

```text
<HEARTH_DATA_DIR>/crash-reports/crash-*.json
```

Default `HEARTH_DATA_DIR` is `data/` in development and `~/Library/Application Support/Hearth/data/` when installed via the Mac app.

## Sharing with the team

Manually attach a report only if you are comfortable with any file paths it contains. There is no in-app “upload” button in the private beta.

## Future

A voluntary upload channel (if ever added) would require explicit consent and a privacy policy — not part of M7.