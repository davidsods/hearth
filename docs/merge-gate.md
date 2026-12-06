# Merge gate

Rules for merging pull requests into `main`. Agents and humans follow the same gate.

## Merge rules

### (a) Tooling, test, docs, and CI PRs

Merge on **green CI at the exact head SHA** on the PR. No Mac eval or Telegram round trip unless the change is user-facing agent behavior (see below).

### (b) Features behind flags

Ship new product behavior **behind default-off feature flags**. **Merge** flagged feature PRs on **green CI at the exact head SHA** on the PR. The **Mac acceptance run** happens on **`main` after merge**, not as a PR blocker. A flag turns **on** only after that feature's acceptance scenarios pass:

1. The feature's scenarios in the [hearth-nb use-case registry](../hearth-nb/acceptance/registry.yaml) (HEA-182) at **5/5 on both models** (`llama3.2` and `gpt-oss:20b`) on the Mac:

   ```bash
   python -m hearth_nb.acceptance --real-model llama3.2 --repeat 5
   python -m hearth_nb.acceptance --real-model gpt-oss:20b --repeat 5
   ```

2. A **CI scenario proven to fail on the PR's base commit** (red on the base, green on the head).

That bar **replaces** a Mac eval on an unnamed "relevant dataset" and a bare single Telethon round trip as the flag-on standard.

The **2-point** `default.yaml` comparative bar **stays** for the #164 / #137 parity train. Per-use-case acceptance is **in addition** to that train, not a replacement for it.

`engine_supported: false` in the registry is a gap. It does not count as a pass and cannot turn a flag on.

### (c) Failed evals

When a Mac eval or gate fails for a merge candidate **before merge**, **open a fix ticket in Linear within one hour** (link the PR SHA and eval log). Do not merge until the gate passes or the change is reverted.

When a flagged feature **merged on green CI** but a **post-merge Mac eval, acceptance run, or Telegram round trip on `main` fails**, **open a Linear fix ticket within one hour** (link the merged SHA and eval log), **add the ticket to the [pending-eval list](./pending-evals.md)**, and keep the feature flag **off** until that ticket is **closed**. A failed acceptance run under rule (b) is that kind of failure.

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

### (h) Agent branches — first commit and CI

Cloud and Cursor agents working on **`cursor/**`** (and the same rules for **`dlsotir/**`**) must keep every pushed commit covered by CI:

1. **Open the PR on the first commit** to the branch. Do not batch a second commit with the first push and only then open the PR.
2. **Never amend or force-push the first SHA** after the PR is open. Add follow-up commits or rebase onto `main` instead so `pull_request` checks attach to new heads without orphaning the opening commit.
3. **Before the first push**, run `python3 -m pytest hearth-nb/tests -q --tb=short` from the repo root (with the project venv / `pip install -e ".[dev]"` as in [AGENTS.md](../AGENTS.md)), plus any root `tests/` modules your change touches.

CI runs on **push** to `main`, `cursor/**`, and `dlsotir/**` (subject to each workflow’s `paths` / `paths-ignore` filters) and on **pull_request** to `main`, with concurrency so the two events for the same branch do not burn duplicate runners; pushes to **`main`** are never auto-cancelled.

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

### Acceptance scenarios (flag-on)

- Registry: [hearth-nb/acceptance/registry.yaml](../hearth-nb/acceptance/registry.yaml). Scenarios enter through the nb Telegram channel.
- Mac, both models, repeat 5: `python -m hearth_nb.acceptance --real-model <model> --repeat 5`.
- CI: `pytest -m acceptance` in the hearth-nb job. It fails when a registered use case has no scenario. The summary is pass, fail, and gap per use case. A gap (`engine_supported: false`) is not a pass.
- A scenario that proves a fix must fail on the PR's base commit.

### Mac eval

Run on David’s Mac or via the eval queue (`docs/TESTING.md` — HEA-84). Publish jobs with `hearth eval enqueue`; the worker never passes `--write-baseline-metrics`.

## Linear workflow

| PR type | Linear status |
|---------|----------------|
| **Flagged feature** | **`Merged - verifying`** after merge, with a [merge record](#f-merge-record) comment → **`Done`** after that feature's acceptance scenarios are 5/5 on both Mac models and the CI scenario was red on the base commit (rule (b)). |
| **Tooling / test / docs / CI** | Straight to **`Done`** when CI is green (and any exempt notes are recorded). |

## See also

- [AGENTS.md](../AGENTS.md) — agent orientation and hot files  
- [ci-notes.md](./ci-notes.md) — what each CI job does  
- [pending-evals.md](./pending-evals.md) — open post-merge verify / failed-eval tickets  
- [RELIABILITY.md](./RELIABILITY.md) — `--gate` and baselines  
- [REGRESSION-EVAL-POLICY.md](./REGRESSION-EVAL-POLICY.md) — bug-fix eval cases  
- [AFTER-EVERY-TASK.md](./AFTER-EVERY-TASK.md) — post-merge checklist
- [Ticket and PR rules (2026-12-04)](../AGENTS.md#ticket-and-pr-rules-effective-2026-12-04) and [.github/ISSUE_TEMPLATE/feature.md](../.github/ISSUE_TEMPLATE/feature.md)