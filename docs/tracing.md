# Local turn tracing (HEA-77)

Hearth records one **trace per inbound turn** so web-search, weather, and tool failures can be
debugged from facts instead of guesses. Traces are **local only**: they live in
`$HEARTH_DATA_DIR/traces.db` (SQLite, mode 0600) on the Mac and are never uploaded.

## What a trace contains

| Field | Source |
|-------|--------|
| User message, final reply, status/error | `ConversationService.handle_turn` |
| Routed intent + tool profile | `turn_policy.route_turn` (+ approval / preference / web pre-search / URL fetch) |
| Tools offered | `PrepareTools` wire list for the turn, and per model call |
| Each model call: model, `num_ctx`, latency, input/output tokens, output | PydanticAI OpenTelemetry instrumentation (`chat <model>` spans) |
| Each tool call: name, arguments, result or error | PydanticAI instrumentation (`execute_tool <name>` spans) |
| Web pre-search, each search attempt / retry, deterministic URL fetch | Hearth spans + events |
| Telegram send retries | `telegram.send_retry` events |

All strings pass through `secret_redaction.redact_secrets` plus exact-value redaction of the
configured Telegram token / API keys and Telegram chat ids. The chat is stored only as a
hash (`telegram:3f9c…`).

## Viewing traces

```bash
# last 10 turns (newest first)
hearth-daemon traces --last 10
# one turn in full (prefix of the trace id is enough)
hearth-daemon traces --id 3f9c2a1b
# machine-readable
hearth-daemon traces --last 5 --json
```

From a dev checkout: `PYTHONPATH=src python -m hearth_daemon traces --last 5`. The CLI reads
`HEARTH_DATA_DIR` (the installed daemon uses `~/Library/Application Support/Hearth/data`).

In Telegram (owner chat only = first id in `HEARTH_TELEGRAM_ALLOWED_CHAT_IDS`):

* `/traces` — last 3 turns, `/traces 8` — last 8 (max 10)
* `/traces <id>` — one turn in detail (truncated to fit a Telegram message)

## Diagnostics bundle

`hearth-daemon diagnostics [--out DIR] [--traces N]` writes a zip with the last N traces
(default 50, redacted), redacted log tails, runtime status, and non-secret config. Nothing is
sent anywhere; attach the zip yourself if you want to share it.

## Evals

Every eval run records its trace id. Failing / flaky rows print `traces=<id,…>`, and the end
of the run prints `TRACES_DB: <path>` plus the command to open a trace. `run-summary.json`
in the eval work dir lists trace ids per case. Grading and baselines are unchanged.

## Round-trip harness

`make roundtrip` (see [telegram-roundtrip.md](telegram-roundtrip.md)) reads this database
after each live Telegram reply. A case with `required_tool` passes only when that name is
in the turn's `tools_invoked` list or on a matching tool / pre-search span, and the span
is not a failure (`status: error`, `ok: false`, or a `TOOL_ERROR` result). A broken tool
fails that case with one plain sentence. Grading never uploads the trace.

## Capture a failed turn as a draft eval case (HEA-95)

```bash
hearth eval capture <trace-id> --yes
# or, from a checkout:
PYTHONPATH=src python -m hearth_daemon eval capture <trace-id> --yes
```

This reads the turn (and earlier turns in the same chat) from `$HEARTH_DATA_DIR/traces.db`
and writes one draft under `evals/captured/`. The draft has the user message, prior turns,
the tool that should have been called, and an expected-answer check (`require_substrings`)
for you to edit. It loads in the existing pydantic-evals runner. Promote it into
`evals/reliability-telegram-tools.yaml` (or the matching suite) after review.

Personal data is printed before the file is saved. Add `--redact` to replace emails, phones,
tokens, and introduced names. Without a terminal, pass `--yes` or the command prints the
review and does not write. Capturing the same trace again overwrites that draft.

In the owner Telegram chat, `/badreply` captures the last turn and replies with the saved
path (no model call). `/badreply redact` rewrites the same file.

Ad-hoc files named `captured-*.yaml` are gitignored. The `hea65`, `hea82`, and `hea83`
files in that folder are synthetic examples of those failures.

## Settings

| Env | Default | Meaning |
|-----|---------|---------|
| `HEARTH_TRACING` | `1` | `0` turns tracing off |
| `HEARTH_TRACING_MAX_TURNS` | `500` | keep only the newest N turns |
| `HEARTH_TRACING_MAX_MB` | `50` | when the DB grows past this, drop the oldest half and VACUUM |

## Why no network exporter can turn on

Hearth builds a **private** `TracerProvider` (never `set_tracer_provider`) whose only span
processor is `LocalSqliteSpanExporter`. `OTEL_EXPORTER_OTLP_*`, `OTEL_TRACES_EXPORTER`, and
`LOGFIRE_*` are read only by auto-instrumentation / `logfire.configure()`, which Hearth never
calls. Tests assert this with those env vars set. Tracing failures are logged and swallowed;
they never change a reply.

## Build vs buy

Chosen: **opentelemetry-sdk** (Apache-2.0) + **PydanticAI's built-in instrumentation** (MIT),
with a ~100-line local SQLite exporter. Considered: Logfire (cloud — rejected, data leaves the
Mac), Jaeger/Zipkin/Phoenix local collectors (extra server process and setup step — rejected
for now), OTel `ConsoleSpanExporter` / file JSON (no retention or query — rejected).
