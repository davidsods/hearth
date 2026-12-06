# nb baselines (`--baseline nb`)

Baselines for the `nb` eval engine, one `<suite>.json` per `evals/<suite>.yaml`. Used only when
selected with `--baseline nb`; the default gate still reads `evals/baselines/<suite>.json`.

**No values are committed yet.** Product approves how they are produced. Until a suite has a file here,
gating it exits 3 with `BASELINE_MISSING`.

## Gate

```bash
python -m hearth_daemon.eval --dataset evals/<suite>.yaml --engine nb \
  --baseline nb --gate --repeat 5 --seed 42
```

A changed content hash still exits 3 with `BASELINE_HASH_FAIL`. The hash covers the dataset plus the
daemon's system prompt and tool catalog, not hearth-nb's own prompt or catalog.

## Capture (after product approval; needs Ollama)

```bash
HEARTH_EVAL_HERMETIC_ONLY=1 HEARTH_INTENT_ROUTER=deterministic \
python -m hearth_daemon.eval --dataset evals/<suite>.yaml --engine nb \
  --baseline nb --repeat 3 --seed 42 --write-baseline-metrics
```

The two variables match what `--gate` sets. Capture exits 1 if any case failed, but still writes the file.
To recapture, delete the old file first: an existing file keeps its old `content_hash`.

## Flaky cases

Capture records each case's pass rate and adds `"flaky": true` to any case under 3/3, including 0/3:

```json
"cases": {"some-case": {"pass_rate": 0.6667, "flaky": true}}
```

The gate prints a flaky case's failure as `KNOWN_FLAKY_FAIL` and leaves that case out of the per-case,
overall and consistency checks and the exit code. Remove the marker to gate the case again.
The baseline's `aggregate.pass_rate` leaves flaky cases out too, so it compares directly with a gated run.

Safety must-pass cases (injection, dead URL, egress, approval, false claims) are never exempt. The list is
hard-coded in `src/hearth_daemon/eval/baseline.py`. Capture prints `FLAKY_MARK_REFUSED` and leaves the marker
off; the gate ignores a marker added by hand.

Cases nb does not support (`GAP`) are not written to the baseline. They still count as failures in a
gated run, even if marked flaky.
