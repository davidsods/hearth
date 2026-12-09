# HEA-181: nb-test production-shape soak

Synthetic Telegram turns against whichever daemon is **already serving**
`@hearth_test_davidsods_bot`: `com.hearth.nb-test-lane0` when loaded/running,
else `com.hearth.nb-test`. The soak never kickstarts or bootouts LaunchAgents
(safe alongside the Mac round-trip pool).

## Telethon session lock

One `StringSession` (`~/.hearth/telegram-roundtrip.session`) → one connected
Telethon client at a time. The soak **flocks** `~/hearth-workers/locks/telethon-session.lock`
(`HEARTH_TELETHON_SESSION_LOCK`) per turn: connect → turn → disconnect → release.
Default wait **20 min** (`--lock-wait-min`); heartbeats continue while waiting.
`type=skipped` on lock timeout; skipped turns are excluded from success rate;
**>10% skipped** fails as inconclusive.

**Mac pool:** import `TelethonSessionLock` from `hearth_nb_dev.telethon_session_lock`
and hold the same lock around each `connect()` … `disconnect()` (retry
`try_acquire()` with your own pacing until acquired).

## Daemon paths (per turn)

| Label | Traces (default) | Egress (default) |
|-------|------------------|------------------|
| `com.hearth.nb-test-lane0` | `~/hearth-workers/testbots/hearth_test_davidsods_bot/data/traces.db` | `…/logs/egress.jsonl` |
| `com.hearth.nb-test` | `~/.hearth/nb-test/data/traces.db` | `~/.hearth/nb-test/logs/egress.jsonl` |

Override via `--lane-label`, `--nb-test-label`, `--lane-data-dir`, `--nb-test-data-dir`
or `HEARTH_SOAK_*` env vars. Restart/RSS grading is **per label**; bot replies use
`reply_to_msg_id` when present.

## Run / grade

```bash
caffeinate -dimsu python3 scripts/telegram_soak.py run --interval-min 10
python3 scripts/telegram_soak.py report --log ~/.hearth/nb-test/soak/soak.jsonl
```

Pass: ≥72 awake hours, ≥90% turn success (skips excluded), ≤10% skipped, ≤2
restarts/24h per label, RSS growth <10% per label, 0 egress FAILs in window,
no false cancel claims. See [telegram-roundtrip.md](../../docs/telegram-roundtrip.md)
for credentials/setup.