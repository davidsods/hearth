# Telegram round-trip harness (HEA-94)

`make roundtrip CASES=smoke` logs in as a **dedicated Telegram user** (not the Hearth bot),
sends the cases in [`evals/roundtrip/smoke.yaml`](../evals/roundtrip/smoke.yaml) (fast smoke,
about two minutes on an M-series Mac), waits for each reply, and checks:

* the reply matches `expect_regex`
* the reply arrived within `max_latency_s`
* when the case sets `required_tool`, that tool ran in the local [HEA-77 trace](tracing.md)
  and the trace does not record a failure (`status: error`, `ok: false`, or `TOOL_ERROR`)
* when the case sets `expect_no_tools`, the trace's `tools_invoked` list is empty

**Repeats** come from `--repeats`, then the suite YAML `repeats` field, then **5**.
[`smoke.yaml`](../evals/roundtrip/smoke.yaml) sets `repeats: 2`. Override with
`make roundtrip CASES=smoke REPEATS=3`.

Nightly coverage: [`evals/roundtrip/full.yaml`](../evals/roundtrip/full.yaml) (`CASES=full`).

Long soak (HEA-181, nb-test only): [`evals/roundtrip/SOAK.md`](../evals/roundtrip/SOAK.md).
Document sends (Telethon `send_file` + optional caption):
[`evals/roundtrip/documents.yaml`](../evals/roundtrip/documents.yaml).
Pass tokens must appear only in the file body (HEA-184), not in the caption; CI
[`hearth_nb_dev.test_quality.documents_roundtrip`](../hearth-nb-dev/src/hearth_nb_dev/test_quality/documents_roundtrip.py)
rejects caption-echo grading.

The nb document suite uses the `com.hearth.nb-test` LaunchAgent, which sets
`HEARTH_NB_DOCUMENT_QA_ENABLED=1` in `scripts/com.hearth.nb-test.plist.template`,
Run it with `make roundtrip CASES=documents TARGET=nb`. The preference-upload case
checks the trace for `save_preference` and grades durable storage from
`nb/hearth.db` when that file exists or when `HEARTH_NB_PREFERENCE_TURN_ENABLED` is
on (the nb test daemon default). Otherwise it falls back to legacy
`nb/preferences.db` under the trace database's directory. The next case checks the
math answer for references to the uploaded document and accepts a reply without a
tool call.

Run the synthetic OGG/Opus voice notes as separate jobs using
[`voice-two-plus-two`](../evals/roundtrip/voice-two-plus-two.yaml),
[`voice-silence`](../evals/roundtrip/voice-silence.yaml), and
[`voice-noise`](../evals/roundtrip/voice-noise.yaml) as `--cases` with `--target nb`.
[`voice.yaml`](../evals/roundtrip/voice.yaml) is the combined suite.
Use the YAML `env` block to configure the test daemon. For the harness preflight,
make the same Whisper binary and model available to the harness process.
With no model override, Whisper prefers `ggml-small.en.bin` at 24 GiB of RAM
or more and `ggml-base.en.bin` below 24 GiB or when RAM is unknown. It uses the
other pinned model under `~/.hearth/models` if the preferred file is missing.
The [`setup-voice-whisper.sh`](../hearth-nb/scripts/setup-voice-whisper.sh)
script installs the RAM-tier model by default (the voice RT suites pin `ggml-base.en.bin`, so install it with `HEARTH_NB_WHISPER_MODEL=~/.hearth/models/ggml-base.en.bin bash hearth-nb/scripts/setup-voice-whisper.sh`), and prints the RAM-tier choice and the model size. The test daemon also needs
`ffmpeg` on its PATH if macOS `afconvert` cannot decode the OGG fixtures.
Missing Whisper prerequisites produce `RESULT: BLOCKED needs_whisper`
and a JSON report before the CLI connects to Telegram.

### HEA-530 voice requests

`HEARTH_NB_TELEGRAM_VOICE_ACTIONS_ENABLED=1` enables voice notes and Telegram audio attachments.
Local whisper.cpp uses `afconvert` or an LGPL `ffmpeg` build for formats such as Ogg/Opus. Temporary audio is deleted before transcript delivery.
Standalone public web searches can run when web research is enabled. Other voice requests require the original sender to type the single-use `confirm voice …` command in the same chat and topic within five minutes. Normal action approvals still apply.
Say or caption “save this voice note” to request a copy in `kept-voice` after confirmation.

For HEA-298, enable thread history on the lane (`HEARTH_NB_HISTORY_ENABLED=1`).
After each voice suite finishes, run the read-only SQL check before the next
job on that lane. The pool clears the lane's thread history before its next job.
Use the matching case name (`two_plus_two`, `silence`, or `noise`).

```bash
python3 scripts/hea298-voice-rt-rows.py --case two_plus_two \
  --db "$lane_data_dir/nb/hearth.db" --data-dir "$lane_data_dir" --chat-id "$chat_id" \
  --since "$suite_started_at" --report "$roundtrip_report.json"
```

`--since` rejects a pair written before the suite started, and `--report`
compares the stored assistant row with the reply the round trip observed.

If the database has only one Hearth chat, `--chat-id` can be omitted. The check
also scans the lane's `inbound-tmp` for leftover audio files. If all three lanes
are still available, check them in one command before any lane is reused.

```bash
python3 scripts/hea298-voice-rt-rows.py \
  --check "two_plus_two=$math_lane/nb/hearth.db" \
  --check "silence=$silence_lane/nb/hearth.db" \
  --check "noise=$noise_lane/nb/hearth.db" \
  --since "$suite_started_at"
```

Combined mode requires `--since` and a different lane database for each case.

For one exit code covering the three round trips, the SQL rows and leftover
audio, run `scripts/hea298-voice-rt-acceptance.py` with one
`--lane CASE=BOT,DATA_DIR` per case. With `--skip-run --report-dir DIR --since TIME`
it grades reports already produced (for example by rtpool). The checker requires
exactly two rows since `--since`, and checks each report is for that case and passed.

**List suites** on the test bot can clear stale `groceries` rows before cases run.
Set `suite_setup: reset_groceries_list` in the case YAML, or pass
`--suite-setup reset_groceries_list` on `scripts/telegram_roundtrip.py run`, or set
`HEARTH_RT_SUITE_SETUP=reset_groceries_list`. The reset runs only when
`traces.db` lives under `~/.hearth/{nb-test,daemon-test}/data`, never production
data dirs.

Before the first case, when Ollama is reachable, the harness sends one tiny
`/api/generate` warm request (`--warm`, default on; `--no-warm` to skip) with
`--warm-keep-alive` (default `30m`). The JSON report records run `duration_s`,
per-attempt `overhead_s` (reply wall time minus traced model time when known),
and first-token p50/max from HEA-77 model spans.

Stdout is a pass-rate table (with per-case overhead) plus `REPORT: <path>` and
`RESULT: PASS` or `RESULT: FAIL`. The JSON report is mode `0600` under
`~/.hearth/roundtrip-report.json` unless `--report` is set. The default
95% pass threshold is per case (exit **1** below threshold).

The user client is **[Telethon](https://pypi.org/project/Telethon/) 1.46.0 (MIT)**. It is an
optional extra and is **not** installed into `Hearth.app`. Pyrogram and Hydrogram are
LGPL-3.0 and are not used. See [Build vs buy](build-vs-buy.md).

## One-time test-account setup

Do this **once, on the Mac, yourself**. The agent and CI cannot log in. `make roundtrip`
never asks for a phone number, a login code, or a bot token. If no session is saved it
prints these steps and exits **3**.

1. Create a dedicated Telegram **user** for round trips. Do not reuse the Hearth bot.
2. At <https://my.telegram.org> create an application. Keep `api_id` and `api_hash` on
   this Mac. Store them in the login keychain (placeholders only — type your own values,
   do not commit them):

   ```bash
   security add-generic-password -U -A -s hearth.telegram-roundtrip -a api_id -w '<api_id>'
   security add-generic-password -U -A -s hearth.telegram-roundtrip -a api_hash -w '<api_hash>'
   ```

   Or write `~/.hearth/telegram-roundtrip-api.json` with mode `0600` (outside the repo)
   containing `api_id` and `api_hash`.

3. Install the extra into the interpreter you will use to run the harness, then log in
   once. Telethon asks for the phone number and the code Telegram sends:

   ```bash
   pip install 'hearth-daemon[roundtrip]'
   python scripts/telegram_roundtrip.py login
   ```

   The session is saved to `~/.hearth/telegram-roundtrip.session` (mode `0600`) and, when
   `security` is available, to keychain service `hearth.telegram-roundtrip` account
   `session`. The value is not printed.

4. Round trips target only the dedicated test bots (the three original lanes plus rtpool lanes 3-9 in hearth-nb; the frozen hearth_daemon mirror keeps its original three): **`@hearth_test_davidsods_bot`** (the
   default), `@hearth_test_1_davidsods_bot`, `@hearth_test_2_davidsods_bot`, and `@hearth_test_3_davidsods_bot` through `@hearth_test_9_davidsods_bot` (extra rtpool lanes). The harness
   refuses any other `--bot`. See [Test bot lanes](#test-bot-lanes).
5. Use a **test daemon** LaunchAgent, not production `com.hearth.daemon`:

   * `make roundtrip TARGET=old` (default) — `com.hearth.daemon-test`
   * `make roundtrip TARGET=nb` — `com.hearth.nb-test` (`scripts/install-nb-test-launch-agent.sh`)

   The harness stops the other test daemon before it runs so only one process polls the test bot.

   With tracing left on for the active test daemon data dir:

   ```bash
   make roundtrip CASES=smoke
   ```

   `make` uses `.venv/bin/python` when that exists, otherwise the installed app
   venv (`~/Library/Application Support/Hearth/venv`), otherwise `python3`.
   Install the extra into that same interpreter. Override with `make roundtrip PYTHON=...`.

Nothing from steps 2–3 belongs in git, Linear, CI logs, or a pull request. `*.session` and
`telegram-roundtrip-api.json` are gitignored. A session file that is group- or
world-readable is refused until you `chmod 600` it.

## Test bot lanes

`hearth_daemon.telegram_roundtrip.run_lanes(client, lanes, repeats=...)` runs one suite per test bot
concurrently over one Telethon client. Never open a second client on the same session
(`AUTH_KEY_DUPLICATED`). Each lane is pinned to its chat after a numeric-id check, so a reply cannot
be attributed to the wrong lane. Each lane needs its own daemon `HEARTH_DATA_DIR`, with that
directory's `traces.db` as the lane's `traces_path`. `run_lanes` does not start or stop daemons, and
the `run` command still drives one `--bot` at a time.

**Numeric ids.** `run_lanes` refuses a bot whose Telegram id is not configured. Ids are not secrets.
With no ids configured, `run_lanes` fails closed. Set them in the environment of the process that
calls `run_lanes`:

```bash
HEARTH_ALLOWED_TEST_BOT_IDS="<id>:hearth_test_davidsods_bot,<id>:hearth_test_1_davidsods_bot,<id>:hearth_test_2_davidsods_bot"
```

Or fill in `ALLOWED_TEST_BOTS` in `hearth_nb/test_bot_token.py` (the harness reads that table; the frozen
`hearth_daemon` copy no longer controls it); the env var cannot change an id set there. The single-bot `run` CLI still only checks the `@username` allowlist (it holds no bot
token).

## Exit codes

A Mac eval queue (HEA-84) can enqueue this as one job. The contract is the CLI, not a
library call:

| Code | Meaning |
|------|---------|
| 0 | Every case met `--min-pass-rate` (default 0.95) |
| 1 | Graded failure. The JSON report is still written |
| 2 | Bad arguments or case file |
| 3 | No saved user session. Instructions on stderr. No prompt |
| 4 | Missing Whisper prerequisites for a voice suite, missing Telethon, or client connection failure |

```bash
python scripts/telegram_roundtrip.py run \
  --cases smoke \
  --repeats 5 \
  --bot '@YourHearthBot' \
  --report "$HOME/.hearth/roundtrip-report.json"
echo $?
# stdout ends with REPORT: <absolute path>
```

`--cases smoke` loads `evals/roundtrip/smoke.yaml`. `--cases full` loads the nightly suite.
A path to another YAML file works the same way. The harness does not update eval baselines.

Post results to GitHub and/or Linear (never prints `LINEAR_API_KEY`):

```bash
./scripts/post-verify-results.sh \
  --report "$HOME/.hearth/roundtrip-report.json" \
  --pr 110 --linear-issue HEA-94 --dry-run
```

## What a broken tool looks like

If the trace shows `search_web` ran and the pre-search span has `ok: false` or a
`TOOL_ERROR` result, the matching case fails with one plain line, for example:

```text
required tool 'search_web' failed: TOOL_ERROR: Web search failed: index unavailable
```

That line is the whole message. There is no traceback in the table or the JSON report.

## Linux tests

`tests/test_telegram_roundtrip.py` runs on Ubuntu with a fake client that implements the
same async methods the harness calls (`connect`, `send_message`, `get_messages`). It does
not import Telethon and does not read the login keychain.
