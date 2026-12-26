# Hearth reliability standard (HEA-66)

Every shipped feature must be **reliable, consistent, and deterministic** under repeat testing. This document is the bar for evals, the regression gate, model bake-offs, and feature PRs.

## Repeat-run eval harness

- Run each case **at least five times** (`--repeat 5`, default for `--v2` and `--gate`).
- **`--seed 42`** is the canonical seed (logged in the summary; `TestModel` uses it; Ollama runs log seed explicitly).
- Per case we record:
  - **pass count** and **pass rate** across repeats
  - **outcome consistency** — same pass/fail on every repeat (flaky = mixed outcomes)
  - **tool-sequence variance** — `0` when every repeat invokes the same tools in the same order
- Suite summary includes **outcome consistency rate** (fraction of cases with identical pass/fail across all runs) and lists **FLAKY_CASES** / **TOOL_SEQUENCE_VARIANT_CASES**.

```bash
./scripts/hearth-eval.sh --v2 --repeat 5 --seed 42 --mode full-agent
```

## Pass-rate thresholds

- **95%** minimum pass rate **per case** (default `per_case_min_pass_rate` in baseline JSON).
- **95%** minimum **overall** suite pass rate (`min_pass_rate`).

With five repeats, 95% requires **5/5** passes per case.

## Regression gate (`--gate`)

```bash
./scripts/hearth-eval.sh --v2 --gate --seed 42
# CI / smoke without Ollama:
./scripts/hearth-eval.sh --dataset evals/reliability-tools.yaml --mock --gate
```

`--gate` implies `--check-baseline`, requires `repeat >= 5`, uses **hermetic** cases only (`HEARTH_EVAL_HERMETIC_ONLY`), and compares against **`evals/baselines/<suite-stem>.json`** (legacy `evals/baseline.json` for `v2.yaml`).

The gate fails when:

- content hash mismatches the baseline (prompt / tools / dataset changed without refresh)
- any case or overall pass rate is below threshold
- metrics **regressed** vs the committed baseline (pass rates or outcome consistency)

Exit codes: `5` = gate failure (see `GATE_FAIL:` lines on stderr).

## Implementation expectations

| Area | Requirement |
|------|-------------|
| Common intents | Prefer **fixed code paths** or **constrained schemas** (evaluators encode expected behavior). |
| Tool calls | Validated with `ExpectedToolsCheck` / `HearthBehaviorCheck`; one schema retry (`tool_retries=1`); at most **7** tools offered (`MAX_OFFERED_TOOLS_PER_TURN`) and at most **7** model tool calls (`tool_calls_limit`); graceful failure copy when a tool cannot run. |
| Action claims | After the turn, `verify_claimed_actions` reads PydanticAI tool results (and `hearth.db` for saves). A reply cannot confirm a save, send, reminder, calendar write, or lookup that no successful result backs (HEA-68). |
| Side effects | **Idempotent** actions (prefs, approvals, skills) — eval resets DB/prefs per case. |
| Telegram | Real round-trip tested **three times** (`hearth-telegram-e2e.sh` / Mac verify). |

## Feature sweep on the default model (Mac, `qwen4:35b-a3b`)

`scripts/feature-reliability-sweep.py` runs every dataset in `evals/features/` five times on the default
model and writes `evals/baselines/nb/features-qwen4.json`, including the flaky and failing cases:

```bash
~/.hearth/wttrain/.venv-hearth-nb-eval/bin/python scripts/feature-reliability-sweep.py --state /tmp/feature-sweep.jsonl
```

- It resumes from `--state` if interrupted. Use a new state file for a new sweep.
- Each dataset runs in a macOS sandbox (`scripts/feature-sweep.sb`): only this Mac's own network, no app
  automation, and no access to Mail, Calendar, Contacts, Messages or bot tokens.
- `scripted_replies` counts cases that replay a fixed model reply. They check Hearth's code, though a few
  still call the model for a smaller step. Only `model_answers` measures the model.
- A few datasets only make sense on a real model (`hea57`, `hea91`, `hea225`, `hea235`, `hea362`): CI's fake
  model never sends their scripted reply, so they fail there.
- The sweep reports; it does not gate. A case below 5/5 is a known weakness, not an accepted one.

RESULTS_HERE

## Legacy baseline measurement (Mac, llama3.2)

These suites still gate the old daemon. Capture metrics after a green run:

```bash
PY="$HOME/Library/Application Support/Hearth/venv/bin/python"
for suite in v2 tool-call-accuracy reliability-web-search reliability-memory reliability-tools reliability-routing reliability-telegram-tools reliability-everyday reliability-notebook reliability-telegram-documents reliability-thread-summary; do
  "$PY" -m hearth_daemon.eval --dataset "evals/${suite}.yaml" --repeat 5 --seed 42 \
    --write-baseline-metrics --baseline "evals/baselines/${suite}.json"
done
```

Hermetic reliability suites live in separate files from live-web fixes (HEA-65):

- `evals/reliability-web-search.yaml`
- `evals/reliability-memory.yaml` — `rel-recall-after-preturn` is the live recall gate (HEA-81). The harness must run `preturns` before the scored prompt and keep that thread across `restart_before_prompt`. Questions of the form "what is my favorite color?" are answered from SQLite, not from model luck. The case fails when the stored fact is missing, including when the reply guesses the value. Older copies in `v2.yaml`, `default.yaml`, and `poisoned-history.yaml` stay `expected_skip` so those suites do not double-count it.
- `evals/reliability-tools.yaml`
- `evals/reliability-routing.yaml` — HEA-44/47 intent routing, 7-tool cap, schema/fallback checks
- `evals/reliability-telegram-tools.yaml` (Telegram / bug-ticket tool regressions, HEA-67)
- `evals/reliability-everyday.yaml` (math, units, dates, time zones; model not called, HEA-79)
- `evals/reliability-notebook.yaml` (notes, people, past-conversation recall, HEA-75/76/78)
- `evals/reliability-telegram-documents.yaml` (inbound PDF / text / Word, HEA-73)
- `evals/reliability-thread-summary.yaml` (older-thread summary, HEA-70; flag on in eval harness)

## Latency and keep-alive (HEA-74)

- Fixed `HEARTH_OLLAMA_KEEP_ALIVE` on every turn (not model-decided).
- `./scripts/hearth-latency-benchmark.sh --repeat 5` records cold vs warm **chat** and **tool** turn p50/p95; commit results in `evals/baselines/latency-warm.json` on Mac.
- Warm p95 must not regress more than `warm_p95_regression_margin_s` in that baseline when comparing after changes.
- Multi-model latency: reuse `./scripts/hearth-model-bakeoff.sh` (HEA-46) — same p50/p95 columns.

See [`docs/latency-and-keep-alive.md`](latency-and-keep-alive.md).

## Model bake-off

`scripts/hearth-model-bakeoff.sh` runs **default**, **poisoned-history**, and **tool-call-accuracy** with the same repeat/consistency metrics. **`llama3.2`** stays that script's baseline; the product default is `qwen4:35b-a3b`.

A candidate **clearly beats** the baseline when:

1. Pass rate ≥ baseline on every suite.
2. **Outcome consistency** ≥ baseline on every suite.
3. Tool-call suite: pass rate ≥ baseline **+ 5%** *and* **every case ≥ 95%** pass rate.

## Feature PR checklist

Copy into your PR description (also in `.github/pull_request_template.md`):

- [ ] Behavior covered by eval case(s) (hermetic where possible)
- [ ] `--repeat 5` run recorded (pass rates + consistency); no new flaky cases
- [ ] If prompt/tools/dataset changed: `content_hash` + `evals/baselines/*.json` updated on Mac
- [ ] `./scripts/hearth-eval.sh --gate` (or relevant `--dataset … --gate`) passes locally or with `--mock` when hermetic-only
- [ ] Tool errors fail gracefully (no raw JSON / hallucinated success)
- [ ] Idempotent side effects verified
- [ ] If user-facing channel change: Telegram round-trip ×3 on Mac (when applicable)

## See also

- [`docs/EVAL-V2.md`](EVAL-V2.md) — dataset layout and legacy Mac verify
- [`evals/baselines/`](../evals/baselines/) — committed regression metrics

### Supplemental repeat report

Run the developer eval command with `--repeat 5 --reliability-report`.
This prints a report without changing the grade, baseline, merge gate, or
default output. Safety cases use the existing never-exempt classifier. Core
cases cover preference save/recall, sourced web smoke, and fixtures tagged
memory, reminders, documents, calendar, or tools. An all-five score requires
five successful attempts for the same case; a 4/5 case is not an all-five pass.
Skipped, unsupported, and incomplete cases are shown separately from scored n.

The remaining cohort uses the mean of the per-case pass rates and a conservative
95% Hoeffding interval under independent case sampling. Each fixture contributes
one value irrespective of repeats. This does not estimate real-world reliability
or correct for shared fixture designs. Compare runs on the same case set. A
report on a filtered run does not establish coverage of the 100-case headline
target.
