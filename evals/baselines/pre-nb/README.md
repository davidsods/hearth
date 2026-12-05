# Pre-nb reference baselines (not used by `--gate`)

Reference metrics from the **pre–nanobot** (`old`) eval engine, captured on the Mac at git tag
`baseline-pre-nb` (**4c77540**), **2026-12-04** (local), with Ollama models **llama3.2** and **gpt-oss:20b**.
Each `evals/*.yaml` dataset was run once per model with `--mode full-agent --repeat 5 --seed 42`, no reruns,
no `--gate`, and no `--write-baseline-metrics` (JSON assembled from run logs).

These files use the same schema as `evals/baselines/<suite>.json` but live only under this directory.
CI regression gate and `resolve_baseline_path()` use **`evals/baselines/<stem>.json`** at the repo root of
`baselines/`; they do **not** read `pre-nb/`.

Consumers:

- `scripts/nb-parity.sh` — `evals/baselines/pre-nb/<stem>.json` (llama3.2 + `other_models`)
- Per-model gate-format copies — `evals/baselines/pre-nb/<model>/<stem>.json` for explicit `--baseline`

See [`docs/baseline-pre-nb.md`](../../../docs/baseline-pre-nb.md) for the score table and caveats.