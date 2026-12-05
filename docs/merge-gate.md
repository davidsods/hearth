# Merge gate

Rules for merging pull requests into `main`. Agents and humans follow the same gate.

## Merge rules

### (a) Tooling, test, docs, and CI PRs

Merge on **green CI at the exact head SHA** on the PR. No Mac eval or Telegram round trip unless the change is user-facing agent behavior (see below).

### (b) Features behind flags

Ship new product behavior **behind default-off feature flags**. **Merge** flagged feature PRs on **green CI at the exact head SHA** on the PR. The **Mac eval** and **Telegram round trips** run on **`main` after merge**, not as PR blockers. A flag turns **on** only after both pass on the merged commit:

1. A **Mac eval** with `--gate` passes for the relevant dataset(s), and  
2. At least **one Telegram round trip** passes via the Telethon harness (`make roundtrip`).

### (c) Failed evals

When a Mac eval or gate fails for a merge candidate **before merge**, **open a fix ticket in Linear within one hour** (link the PR SHA and eval log). Do not merge until the gate passes or the change is reverted.

When a flagged feature **merged on green CI** but a **post-merge Mac eval or Telegram round trip on `main` fails**, **open a Linear fix ticket within one hour** (link the merged SHA and eval log), **add the ticket to the [pending-eval list](./pending-evals.md)**, and keep the feature flag **off** until that ticket is **closed**.

### (d) Unflagged user-facing changes

Changes that alter agent behavior, prompts, tools, or channels **without** a feature flag require:

1. Mac eval with `--gate`, and  
2. **Three** successful Telegram round trips (batched per merge train; see [Verification](#verification)).

### (e) Stacked PRs

Stacking PRs is OK when it **reduces rebase churn**. Keep each stack layer mergeable independently; restack when the parent moves.

### (f) Merge record

Each merge gets one **record line** (PR comment, Linear note, or `~/.hearth/merge-log`):

```text
PR | sha | CI | eval | flag | ticket | model+fast
```

| Field | Meaning |
|--------|---------|
| `PR` | PR number and title |
| `sha` | Merged commit SHA |
| `CI` | `green` / `n/a` |
| `eval` | Dataset + pass/fail + `--gate` repeat count |
| `flag` | Flag name and on/off at merge |
| `ticket` | Linear id for verifying work or fix |
| `model+fast` | Ollama model id and keep-alive / fast path notes |

### (g) Hot-file concurrency

At most **five open PRs** may touch [**hot files**](../AGENTS.md#hot-files) at once. Queue or split work if the limit is hit.

## Required checks on `main`

Branch protection (and `scripts/ci-check-sha.sh`) expect these **CI** workflow jobs on the merge commit:

1. **`Python tests (pytest)`** — package install, eval regression fixtures, NOTICE packaging smoke, full pytest suite.  
2. **`install/uninstall scripts (bash -n, shellcheck)`** — shell syntax, shellcheck, install/uninstall dry runs.  
3. **`Python dependency licenses (supply chain)`** — `pip-licenses` allowlist for **hearth-daemon** and **hearth-nb** (HEA-123).  
4. **`Privacy egress gate (hearth-nb + mock eval)`** — hermetic hearth-nb chat and mock eval under the HEA-129 egress logger; only loopback Ollama destinations allowed.

The **macOS build (Hearth.app)** workflow also reports **`Xcode Release build (adhoc)`** (real macOS or the Ubuntu stub). See [ci-notes.md](./ci-notes.md).

## Verification

### Eval datasets

- Run each affected eval dataset **once per PR** with **`--gate`** (`repeat >= 5`, hermetic-only in CI where applicable).
- Do **not** immediately re-run the same `--gate` suite on the same SHA “to confirm”; fix flakes with a new commit instead.
- Never pass **`--write-baseline-metrics`** from automation, CI, or cloud agents (see `hearth_daemon.eval.queue`).

### Telegram round trips

- Use the **Telethon harness only**: `make roundtrip CASES=…` / `scripts/telegram_roundtrip.py run` (see [telegram-roundtrip.md](./telegram-roundtrip.md)).
- Target the **dedicated test bot** and a **separate test daemon** (`com.hearth.daemon-test` LaunchAgent label), not the production user bot or `com.hearth.daemon`.
- **Batch** round trips per merge train; **at most one daemon restart** in that batch.
- **Warm the model** (Ollama loaded) before the batch.
- Ubuntu CI covers harness logic via `tests/test_telegram_roundtrip.py`; live sends stay on the Mac.

### Mac eval

Run on David’s Mac or via the eval queue (`docs/TESTING.md` — HEA-84). Publish jobs with `hearth eval enqueue`; the worker never passes `--write-baseline-metrics`.

## Linear workflow

| PR type | Linear status |
|---------|----------------|
| **Flagged feature** | **`Merged - verifying`** after merge, with a [merge record](#f-merge-record) comment → **`Done`** after Mac eval **and** one round trip pass. |
| **Tooling / test / docs / CI** | Straight to **`Done`** when CI is green (and any exempt notes are recorded). |

## See also

- [AGENTS.md](../AGENTS.md) — agent orientation and hot files  
- [ci-notes.md](./ci-notes.md) — what each CI job does  
- [pending-evals.md](./pending-evals.md) — open post-merge verify / failed-eval tickets  
- [RELIABILITY.md](./RELIABILITY.md) — `--gate` and baselines  
- [REGRESSION-EVAL-POLICY.md](./REGRESSION-EVAL-POLICY.md) — bug-fix eval cases  
- [AFTER-EVERY-TASK.md](./AFTER-EVERY-TASK.md) — post-merge checklist
- [Ticket and PR rules (2026-12-04)](../AGENTS.md#ticket-and-pr-rules-effective-2026-12-04) and [.github/ISSUE_TEMPLATE/feature.md](../.github/ISSUE_TEMPLATE/feature.md)