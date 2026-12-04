# Model latency and Ollama keep-alive (HEA-74)

Telegram turns feel broken when Ollama unloads the model between messages. Hearth sets an explicit **`keep_alive`** on every inference request and optionally **preloads** the default model when the daemon starts.

## Configuration

| Variable | Default | Meaning |
|----------|---------|---------|
| `HEARTH_OLLAMA_KEEP_ALIVE` | `30m` | Passed to Ollama on chat and preload (`-1`, `0`, or durations like `30m`, `1h`, `300s`). |
| `HEARTH_OLLAMA_PRELOAD_ON_STARTUP` | `true` | Warm-load `HEARTH_OLLAMA_MODEL` at daemon startup via Ollama’s native API. |

Values are validated at startup (see `tests/test_ollama_keep_alive.py`). Keep-alive is **fixed config**, not chosen per turn by the model (HEA-66).

## Verify keep-alive

After a chat turn, within the keep-alive window:

```bash
ollama ps
```

You should see your `HEARTH_OLLAMA_MODEL` loaded. After `keep_alive` expires, the model may disappear from `ollama ps` until the next turn.

## Measuring latency

**Per-scenario chat/tool probes** (cold vs warm, p50/p95, outliers):

```bash
./scripts/hearth-latency-benchmark.sh --repeat 5 --seed 42 --write-baseline
```

Baseline file: [`evals/baselines/latency-warm.json`](../evals/baselines/latency-warm.json). Regression gate: warm **chat** and **tool** `turn_p95_s` must not exceed the committed baseline by more than `warm_p95_regression_margin_s` (default 2.0s) when refreshed on a Mac.

**Multi-model comparison** (same p50/p95 columns as bake-off): reuse [`scripts/hearth-model-bakeoff.sh`](../scripts/hearth-model-bakeoff.sh) — do not duplicate that harness.

## Daemon / menu bar

When preload is enabled, the first `runtime-status.json` heartbeat includes `model_preload_ok` and `model_preload_detail`. A failed preload does not block the daemon; Ollama errors on turn still surface as clear user messages (HEA-36).

## See also

- [`docs/RELIABILITY.md`](RELIABILITY.md) — repeat-run gate and regression expectations
- [`docs/context-budget.md`](context-budget.md) — `num_ctx` tiering (HEA-42)