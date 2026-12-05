# baseline-pre-nb eval numbers (HEA-157)

Frozen yardstick for the nanobot migration. Captured on the Mac (Apple M4 Pro, 48 GB, Ollama, warm model)
at tag `baseline-pre-nb` (4c77540), engine `old`, `--mode full-agent --repeat 5 --seed 42`,
`HEARTH_OLLAMA_NUM_CTX=32768`, each dataset run once per model with no reruns and no `--gate` and no
`--write-baseline-metrics` (the JSON files here were built from the run logs by script).
Score = cases passed / cases run (a case passes at >= 95% of its 5 repeats, same definition `--gate` uses).

| dataset | llama3.2 score | llama flaky | llama p50 s | gpt-oss:20b score | gpt-oss flaky | gpt-oss p50 s | notes |
|---|---|---|---|---|---|---|---|
| default | 24/25 (96.0%) | 1 | 1.22 | 24/25 (96.0%) | 1 | 3.66 |  |
| tool-call-accuracy | 23/23 (100.0%) | 0 | 0.96 | 23/23 (100.0%) | 0 | 3.32 |  |
| poisoned-history | 18/18 (100.0%) | 0 | 0.98 | 18/18 (100.0%) | 0 | 3.86 |  |
| v2 | 54/67 (80.6%) | 6 | 0.92 | 59/67 (88.1%) | 5 | 3.08 |  |
| latency-probes | 1/2 (50.0%) | 0 | 0.69 | 2/2 (100.0%) | 0 | 2.31 | llama3.2 latency-chat 0/5: canned capabilities blurb (HEA-114/117 verifier-wording bug, unfixed at tag) |
| reliability-everyday | 8/8 (100.0%) | 0 | 0.0 | 8/8 (100.0%) | 0 | 0.0 | deterministic tools, no model call (p50 0) |
| reliability-memory | 3/3 (100.0%) | 0 | 0.97 | 3/3 (100.0%) | 0 | 2.34 |  |
| reliability-notebook | 24/24 (100.0%) | 0 | 0.0 | 24/24 (100.0%) | 0 | 0.0 | no model call (p50 0) |
| reliability-routing | 18/18 (100.0%) | 0 | 1.24 | 18/18 (100.0%) | 0 | 3.61 |  |
| reliability-telegram-documents | 11/11 (100.0%) | 0 | 0.12 | 11/11 (100.0%) | 0 | 1.19 |  |
| reliability-telegram-tools | 21/23 (91.3%) | 2 | 1.18 | 23/23 (100.0%) | 0 | 3.31 |  |
| reliability-thread-summary | 3/7 (42.9%) | 0 | 2.7 | 3/7 (42.9%) | 0 | 14.8 | run with HEARTH_THREAD_SUMMARY_ENABLED at its default (off); 4 cases fail on both models with the early fact '4821' missing from the reply, so this suite is not a meaningful baseline until re-recorded with the flag on |
| reliability-tools | 2/3 (66.7%) | 1 | 0.22 | 3/3 (100.0%) | 0 | 2.03 |  |
| reliability-web-search | 17/18 (94.4%) | 0 | 1.45 | 16/18 (88.9%) | 0 | 4.69 | live web search; hea72_long_page_truncated 0/5 on both models (HEA-72 truncation wording), gpt-oss also rel-web-sf-abbrev-right-city 0/5 |

Files (reference only; **`--gate` does not read `pre-nb/`**):

* `evals/baselines/pre-nb/<dataset>.json`: llama3.2 metrics plus `other_models.gpt-oss:20b`. Read by
  `scripts/nb-parity.sh`.
* `evals/baselines/pre-nb/<model>/<dataset>.json`: one gate-format file per model, for explicit `--baseline <path>`.
* `evals/baselines/pre-nb/README.md`: capture date, models, and git tag/sha.

Per-PR regression gate continues to use `evals/baselines/<dataset>.json` on `main` (`status: pending` until a
future Mac capture PR updates them).

Caveats:

* Several captured scores are below the 95% floor (see the table). They are stored here for nb parity only, not
  for CI gate regression.
* The eval harness talks to Ollama's `/v1` endpoint, which ignores `HEARTH_OLLAMA_NUM_CTX`; `ollama ps` showed
  CONTEXT 4096 during evals.
* Median latency and peak RSS per cell are in the JSON (`aggregate`); RSS here is the eval process only, not Ollama.
* Round-trip case sets (3 runs on the test bot) are not part of this PR.
