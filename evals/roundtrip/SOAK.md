# HEA-181: nb-test production-shape soak

Runs synthetic Telegram turns against **`com.hearth.nb-test`** only (`TARGET=nb`,
`@hearth_test_davidsods_bot`). It never targets production `com.hearth.nb` or
`com.hearth.daemon`.

## Start a 72-hour soak (Mac)

Install the nb-test LaunchAgent and Telethon session first (see
[telegram-roundtrip.md](../../docs/telegram-roundtrip.md)). Keep the machine awake:

```bash
cd /path/to/hearth
caffeinate -dimsu python3 scripts/telegram_soak.py run --interval-min 10
```

`caffeinate -dimsu` disables display sleep, disk sleep, and system idle sleep while
the soak process runs. Logs append to `~/.hearth/nb-test/soak/soak.jsonl` (mode
follows your umask; parent dirs are created automatically).

## Grade the run

```bash
python3 scripts/telegram_soak.py report --log ~/.hearth/nb-test/soak/soak.jsonl
```

Pass bar (David, Dec 6): **≥72 awake hours**, **≥90%** turn success, **≤2**
auto-restarts in any rolling 24h (a third fails), **RSS growth &lt;10%**, **0**
egress FAIL rows in the window (`api.telegram.org` attributed to the Telegram
channel is not a FAIL), and no false action claims on reminder cancel turns.

Turn mix (rotating): plain chat, web question, preference save + recall, reminder
add + cancel.