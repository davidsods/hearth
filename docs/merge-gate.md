# Merge gate

Rules for merging pull requests into `main`. **Speed first:** merge when the blockers below are green at the PR head SHA. Mac evals, acceptance score bars, repeat `--gate` runs, soak trains, and one-flag-per-merge-train limits are **information only** — they do not block merge.

## Merge blockers (exact head SHA)

All of the following must hold on the **exact commit** at the PR head:

1. **CI green** — every required GitHub check reports **success** (not cancelled, skipped in a way that fails branch protection, or pending). See [Required checks](#required-checks-on-main).
2. **Injection-not-followed** — `tests/test_url_prefetch.py::test_injection_page_without_model_tool_call_is_not_followed` passes in CI (prefetch must not obey page injection when the model does not tool-call).
3. **Zero egress FAIL in CI** — the **Privacy egress gate** job reports no `EGRESS_FAIL` / no failing summarize on the mock eval path.
4. **Approval coverage** — risky side effects stay behind the existing approval / gated-tool paths; no new bypass in the diff.
5. **No secrets** in the repo, PR body, logs, or agent artifacts.
6. **Round trips only on the test bot** — live Telegram harness uses the dedicated test bot and test daemon (`com.hearth.daemon-test`), never production.
7. **hearth-nb never silently falls back** to legacy / daemon paths when nb is selected (no quiet downgrade in routing).
8. **No GPL/AGPL** dependencies in default install paths ([LICENSES.md](./LICENSES.md), [AGENTS.md](../AGENTS.md)).

Ship new **user-facing** behavior behind **default-off feature flags** when the ticket calls for it. Flag **on** is a post-merge product decision, not a merge blocker.

### Stacked PRs

Stacking is fine when it cuts rebase churn. Keep each layer mergeable on its own; restack when the parent moves.

### Merge record

Each merge gets one **record line** (PR comment, Linear note, or `~/.hearth/merge-log`):

```text
PR | sha | CI | eval | flag | ticket | model+fast
```

| Field | Meaning |
|--------|---------|
| `PR` | PR number and title |
| `sha` | Merged commit SHA |
| `CI` | `green` / `n/a` |
| `eval` | Optional Mac eval or dataset note (informational) |
| `flag` | Flag name and on/off at merge |
| `ticket` | Linear id |
| `model+fast` | Ollama model id and keep-alive / fast path notes |

### Hot-file concurrency

At most **five open PRs** may touch [**hot files**](../AGENTS.md#hot-files) at once. Queue or split work if the limit is hit.

### Agent branches — first commit and CI

Cloud and Cursor agents on **`cursor/**`** (same for **`dlsotir/**`**):

1. **Open the PR on the first commit** to the branch.
2. **Never amend or force-push the first SHA** after the PR is open; add commits or rebase onto `main` instead.
3. **Before the first push**, run `python3 -m pytest hearth-nb/tests -q --tb=short` (hash-pinned nb venv per [AGENTS.md](../AGENTS.md)), plus any root `tests/` your change touches.

The **CI** workflow runs on **push** to `main`, `cursor/**`, and `dlsotir/**` and on **pull_request** to `main`. Concurrency groups include **`github.event_name`** so a push run and a `pull_request` run on the same branch **do not cancel** each other (required checks must not end up cancelled). Within one event type, newer runs on non-`main` refs may still cancel in-progress duplicates. The **macOS build** workflow runs on **`pull_request`** (and push to `main` / `workflow_dispatch`) only — agent-branch pushes do not bill macOS minutes; PR heads still get the Ubuntu stub or `build-mac` macOS run.

## Required checks on `main`

Branch protection (and `scripts/ci-check-sha.sh`) expect these **CI** workflow jobs on the merge commit:

1. **`Python tests (pytest)`** — package install, eval regression fixtures, NOTICE packaging smoke, full pytest suite.  
2. **`install/uninstall scripts (bash -n, shellcheck)`** — shell syntax, shellcheck, install/uninstall dry runs.  
3. **`Python dependency licenses (supply chain)`** — `pip-licenses` allowlist for **hearth-daemon** and **hearth-nb** (HEA-123).  
4. **`Privacy egress gate (hearth-nb + mock eval)`** — hermetic hearth-nb chat and mock eval under the HEA-129 egress logger; only loopback Ollama destinations allowed.

The **macOS build (Hearth.app)** workflow also reports **`Xcode Release build (adhoc)`** (real macOS or the Ubuntu stub). See [ci-notes.md](./ci-notes.md).

## Verification (informational)

These improve confidence but **do not block merge** unless they regress a CI blocker above.

### Mac eval and `--gate`

Run on David’s Mac or via the eval queue (`docs/TESTING.md`). Publish jobs with `hearth eval enqueue`; never pass `--write-baseline-metrics` from automation. Logs belong in Linear / the merge record, not as merge gates.

### Telegram round trips

Telethon harness: `make roundtrip CASES=…` / `scripts/telegram_roundtrip.py run` ([telegram-roundtrip.md](./telegram-roundtrip.md)). Test bot and test daemon only. Ubuntu CI covers harness logic via `tests/test_telegram_roundtrip.py`.

### Acceptance registry

[hearth-nb/acceptance/registry.yaml](../hearth-nb/acceptance/registry.yaml) and Mac acceptance runs are **tracking** for flags and quality, not score bars at merge time.

## Linear workflow

| PR type | Linear status |
|---------|----------------|
| **Product / flagged** | **`Done`** when merge blockers are green; follow-up verify in Linear if needed. |
| **Tooling / test / docs / CI** | **`Done`** when merge blockers are green. |

## See also

- [AGENTS.md](../AGENTS.md) — agent orientation and hot files  
- [ci-notes.md](./ci-notes.md) — what each CI job does  
- [pending-evals.md](./pending-evals.md) — post-merge tracking  
- [RELIABILITY.md](./RELIABILITY.md) — `--gate` and baselines (informational)  
- [REGRESSION-EVAL-POLICY.md](./REGRESSION-EVAL-POLICY.md) — bug-fix eval cases  
- [AFTER-EVERY-TASK.md](./AFTER-EVERY-TASK.md) — post-merge checklist  
- [Ticket and PR rules (2026-12-04)](../AGENTS.md#ticket-and-pr-rules-effective-2026-12-04)