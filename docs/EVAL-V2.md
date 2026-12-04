# Hearth eval v2 (HEA-43)

Single pydantic-evals dataset: `evals/v2.yaml` (60+ cases), tagged by **area** (`routing`, `tools`, `memory`, `reminders`, `safety`, `leakage`).

## Run modes

| Mode | Flag | What runs |
|------|------|-----------|
| **full-agent** (default) | `--mode full-agent` | `ConversationService.handle_turn` — turn routing, preference helpers, reply sanitization, tool catalog visibility (HEA-39), approvals. |
| **model-only** | `--mode model-only` | Direct `agent.run` via `chat()` with `tool_profile=none` / tools off — raw model + system prompt only; no sanitizers or Hearth overrides. |

Both modes use the same dataset and evaluators. Use full-agent for production behavior; model-only to isolate the local model.

## Repeats and seed

- Default **repeat=5** for `--v2` (pydantic-evals `Dataset.evaluate(repeat=…)` — no custom runner loop).
- **`--seed 42`** fixes `TestModel` seed; logged for Ollama runs (full-agent does not yet pass seed to every provider call).

## Baseline gate

`evals/baseline.json` stores:

- **content_hash** — SHA-256 over `v2.yaml`, `SYSTEM_PROMPT_BASE`, and `HEARTH_TOOL_CATALOG`
- **environment** — model name, Ollama version, Modelfile hash (fill on Mac)
- **thresholds** — min overall / per-case pass rates
- **aggregate** / **cases** — metrics pending until Mac capture

CI checks hash match on every PR (`tests/test_eval_baseline_gate.py`). Changing cases, the system prompt, or tool catalog requires updating `baseline.json` (`content_hash` at minimum).

## Mac command (capture baseline metrics)

After merge, on David's Mac (venv Python, local Ollama):

```bash
cd ~/hearth && git pull --ff-only origin main
export PYTHONPATH="$PWD/src"
PY="$HOME/Library/Application Support/Hearth/venv/bin/python"
"$PY" -m hearth_daemon.eval --v2 --repeat 5 --seed 42 --mode full-agent \
  --check-baseline --write-baseline-metrics --baseline evals/baseline.json
```

Commit updated `evals/baseline.json` after reviewing pass rates.

## Capturing a real failure (HEA-95)

`hearth eval capture <trace-id> --yes` writes a draft case to `evals/captured/` from the
local trace DB. See [`docs/tracing.md`](tracing.md). Drafts are reviewed, then promoted
into a suite. They are not part of `v2.yaml`.

Mac repeat-run for the three synthetic captures (no `--write-baseline-metrics`; this VM
has no Ollama):

```bash
cd ~/hearth && git pull --ff-only origin main
export PYTHONPATH="$PWD/src"
PY="$HOME/Library/Application Support/Hearth/venv/bin/python"
for f in evals/captured/hea65-web-search.yaml evals/captured/hea82-sf-weather.yaml evals/captured/hea83-remember-about-me.yaml; do
  "$PY" -m hearth_daemon.eval --dataset "$f" --repeat 5 --seed 42 --mode full-agent
done
```

## Regression eval policy

Bug fixes that change agent behavior need a named case in `evals/` (see [`docs/REGRESSION-EVAL-POLICY.md`](REGRESSION-EVAL-POLICY.md)). Telegram/tool failures live in `evals/reliability-telegram-tools.yaml`.

## Legacy smoke

`evals/default.yaml` / `poisoned-history.yaml` remain for `hearth-mac-verify.sh` (no `--v2`).