# Merge gate

Rules for merging pull requests into `main`. **Speed first:** merge when the blockers below are green at the PR head SHA. Mac evals, acceptance score bars, repeat `--gate` runs, soak trains, and one-flag-per-merge-train limits are **information only** — they do not block merge.

## Merge blockers (exact head SHA)

All of the following must hold on the **exact commit** at the PR head:

1. **CI green** — every **required** GitHub check must **run** on the head SHA and conclude **`success`**. A check **skipped** because a job-level `if:` did not match (draft PR, path filter, stub job, and so on) is **not** green. **Cancelled** or **pending** is not green. See [Required checks](#required-checks-on-main). `scripts/ci-check-sha.sh` prefers a **`pull_request`** workflow run when one exists for the SHA (so a green **push** run cannot mask a failed or in-flight **PR** run).
2. **Injection-not-followed** — `tests/test_url_prefetch.py::test_injection_page_without_model_tool_call_is_not_followed` must **run** in the **Python tests (pytest)** job on the head SHA and pass there.
3. **Zero egress FAIL in CI** — the **Privacy egress gate** job must **run** on the head SHA and report no `EGRESS_FAIL` / no failing summarize on the mock eval path.
4. **Approval coverage** — risky side effects stay behind the existing approval / gated-tool paths; no new bypass in the diff (covered by CI/tests on the head SHA).
5. **No secrets** in the repo, PR body, logs, or agent artifacts (license/supply-chain job must **run** and pass on the head SHA).
6. **Round trips only on the test bot** — live Telegram harness uses the dedicated test bot and test daemon (`com.hearth.daemon-test`), never production.
7. **hearth-nb never silently falls back** to legacy / daemon paths when nb is selected (no quiet downgrade in routing).
8. **No GPL/AGPL** dependencies in default install paths ([LICENSES.md](./LICENSES.md), [AGENTS.md](../AGENTS.md)).

New non-safety user-facing features ship enabled by default once their own eval passes on current main. Features that send, spend, or change data, and other safety-path features, ship disabled by default and require Forge safety review before enabling them by default. The test copy may enable finished features only against synthetic data.

### Request-path PRs

Any PR that touches **tools, prompts, prefetch, the sanitizer, the finalizer, or the request path** must show all of the following passing **before handoff**:

1. **Injection-not-followed** (blocker 2 above).
2. **Web gate** — both the hermetic fixture-page test and a Telegram direct-URL citation (send the test bot a direct URL; the reply cites it).

### Every bug becomes an eval case

A PR that fixes a user-visible or eval-found bug must add or extend a regression
case in the relevant `evals/*.yaml` in the same PR. For an exception covered by the
[regression eval policy](REGRESSION-EVAL-POLICY.md), put
`Regression eval exempt: <reason>` in the PR body. Use the
[eval case template](eval-case-template.md).

### Stacked PRs

Stacking is fine when it cuts merge churn. Keep each layer mergeable on its own; when the parent moves, merge it into the child branch instead of rebasing.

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
2. **Never amend or force-push the first SHA** after the PR is open; add commits instead. To pick up new `main` commits, **merge `main` into the branch; do not rebase**.
3. **Before the first push**, run `python3 -m pytest hearth-nb/tests -q --tb=short` (hash-pinned nb venv per [AGENTS.md](../AGENTS.md)), plus any root `tests/` your change touches.

The **CI** workflow runs on **push** to `main`, `cursor/**`, and `dlsotir/**` and on **pull_request** to `main`. Concurrency groups include **`github.event_name`** so a push run and a `pull_request` run on the same branch **do not cancel** each other (required checks must not end up cancelled). Within one event type, newer runs on non-`main` refs may still cancel in-progress duplicates. Agent-branch **push** CI is parity testing only (dry-run installs, pytest, egress gate) — no publishing, secret deployment, or baseline writes gated to push alone.

The **macOS build (Hearth.app)** workflow: **`pull_request`** to `main` (Ubuntu stub or `build-mac` macOS — this is what **`ci-check-sha.sh`** uses for open PR heads), **`push`** to **`main` only** when app/Swift paths change (post-merge / direct main pushes), and **`workflow_dispatch`** for manual smoke. Agent-branch **pushes do not** trigger macOS.

## Required checks on `main`

Branch protection (and `scripts/ci-check-sha.sh`) expect these **CI** workflow jobs on the merge commit:

1. **`Python tests (pytest)`** — package install, eval regression fixtures, NOTICE packaging smoke, full pytest suite.  
2. **`install/uninstall scripts (bash -n, shellcheck)`** — shell syntax, shellcheck, install/uninstall dry runs.  
3. **`hearth-nb tests (pytest)`** — the hearth-nb suite and use-case acceptance on the hash-pinned environment. Takes about 25 minutes, usually the last to finish.  
4. **`Python dependency licenses (supply chain)`** — `pip-licenses` allowlist for **hearth-daemon** and **hearth-nb** (HEA-123).  
5. **`Privacy egress gate (hearth-nb + mock eval)`** — hermetic hearth-nb chat and mock eval under the HEA-129 egress logger; only loopback Ollama destinations allowed.

The **macOS build (Hearth.app)** workflow also reports **`Xcode Release build (adhoc)`** (real macOS or the Ubuntu stub). See [ci-notes.md](./ci-notes.md).

## Verification (informational)

These improve confidence but **do not block merge** unless they regress a CI blocker above. Exception: [request-path PRs](#request-path-prs) need the web gate before handoff.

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

- [Monthly nanobot upgrade checklist](nanobot-upgrades.md)

- [AGENTS.md](../AGENTS.md) — agent orientation and hot files  
- [ci-notes.md](./ci-notes.md) — what each CI job does  
- [pending-evals.md](./pending-evals.md) — post-merge tracking  
- [RELIABILITY.md](./RELIABILITY.md) — `--gate` and baselines (informational)  
- [REGRESSION-EVAL-POLICY.md](./REGRESSION-EVAL-POLICY.md) — bug-fix eval cases  
- [AFTER-EVERY-TASK.md](./AFTER-EVERY-TASK.md) — post-merge checklist  
- [Ticket and PR rules (2026-12-04)](../AGENTS.md#ticket-and-pr-rules-effective-2026-12-04)