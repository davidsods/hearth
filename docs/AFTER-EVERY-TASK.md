# After every task (agent checklist)

Run this checklist **before you end an agent turn** so Hearth work never sits idle: CI, Mac verification, subscriptions, and the next issue should always have a named owner and wake source.

## 1. CI is running on a runner (not just queued)

For the commit you care about (usually the PR head SHA):

```bash
scripts/ci-check-sha.sh <sha>
```

Interpret the report using [`hearth_nb_dev/ci_check_sha.py`](../hearth-nb-dev/src/hearth_nb_dev/ci_check_sha.py):

| Job detail | Meaning |
|------------|---------|
| `in_progress` | A runner has the job — OK to wait. |
| `queued …m` (under ~15m) | Normal backlog — OK to wait. |
| `stuck queued …m` (over ~15m) | **Not OK** — investigate runner pool, concurrency, or cancel superseded runs. |
| `missing workflow run` | No workflow started yet — wait through the grace window or check `paths-ignore` / draft status. |

Required jobs (see [`ci-minutes.md`](./ci-minutes.md)):

1. **CI** — `install/uninstall scripts (bash -n, shellcheck)`
2. **CI** — `Python tests (pytest)`
3. **macOS build (Hearth.app)** — `Xcode Release build (adhoc)` (real macOS or Ubuntu stub)

**Docs-only PRs** (only `docs/**` and `**/*.md` under [`ci.yml`](../.github/workflows/ci.yml) `paths-ignore`): workflows are skipped on purpose — billed minutes stay at **0**. Record `CI: skipped (docs-only per ci-minutes.md)` in the PR; do not treat missing runs as a stuck queue.

## 2. Name the wake source for every in-flight item

Nothing should be “we’ll check later” without **how** it will resume. For each open thread, write one line:

| In-flight item | Wake source (pick one or combine) |
|----------------|-----------------------------------|
| PR waiting on CI | `cursor-subscriptions` **subscribe_github_ci** on the PR, or poll `ci-check-sha.sh` after a timer |
| PR waiting on review | **subscribe_github_pr** on the PR |
| Linear issue / comment | **subscribe_linear_issue** or **subscribe_linear_comment** |
| Slack coordination | **subscribe_slack_thread** or **subscribe_slack_channel** |
| Mac verify / Telegram E2E | **subscribe_timer** on David’s Mac, or human “Mac is awake” message |
| Release / appcast | **workflow_dispatch** on [`macos-app-release.yml`](../.github/workflows/macos-app-release.yml) |

If you leave a subscription active, say so in the PR or task notes.

## 3. Record state in the task / PR

Update **at least one** durable surface before you stop:

- PR description or a short comment: SHA checked, CI summary, Mac verify result or **Mac-blocked**, wake sources listed.
- Linear issue (if applicable): same summary + link to PR.

Use plain status lines, for example:

```text
CI @ abc1234: PASS (all three required jobs)
Mac verify: BLOCKED (agent VM — David to run hearth-mac-verify.sh)
Wake: subscribe_github_ci on PR #NN
Next: HEA-XX (reliability)
```

## 4. Mac verify and Telegram round trip (when Mac is available)

On David’s signed-in Mac (see [`TESTING.md`](./TESTING.md)):

```bash
~/hearth/scripts/hearth-mac-verify.sh
```

That script covers preflight, `git pull`, daemon + Ollama health, eval suites, and **two Telegram E2E turns** via `hearth-telegram-e2e.sh`.

| Where you run | What to do |
|---------------|------------|
| **Cloud agent VM** | Cannot run Mac verify or live Telegram. Mark **Mac-blocked** and assign wake source (timer / human / Mac-local agent). |
| **David’s Mac** | Run the script; paste exit code and summary into the PR. |

Do not claim Telegram or Screen Recording checks passed unless they ran on a live Mac.

## 5. Pick the next task (priority order)

Choose **one** next issue and start it or leave it queued with a wake source (step 2). Order:

1. **Iteration velocity & tests** — CI green, eval baselines, flaky Mac verify, remove agent idle time (this doc, `ci-check-sha`, subscriptions).
2. **Reliability & fewer setup steps** — install/uninstall, onboarding drift, daemon stability, cheaper CI paths.
3. **Features** — rank by **impact ÷ effort** (user-visible value vs risk and minutes).
4. **Feature branches** — keep product features on a branch until **David approves** merge; do not merge speculative features to `main` without explicit OK.

## Quick reference

| Topic | Doc |
|-------|-----|
| CI triggers & minutes | [`ci-minutes.md`](./ci-minutes.md) |
| Mac verify steps & exit codes | [`TESTING.md`](./TESTING.md) |
| Required job names | [`ci_check_sha.py`](../hearth-nb-dev/src/hearth_nb_dev/ci_check_sha.py) |