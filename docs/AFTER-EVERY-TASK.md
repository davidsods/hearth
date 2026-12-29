# After every task (agent checklist)

Before ending a turn, Pip checks GitHub Actions, runs the applicable verification,
and picks the next item in Product's order. Every open task needs a named owner,
a concrete next step, and a recorded wake source.

## 1. Check GitHub Actions

Check GitHub Actions for the commit you care about (usually the PR head SHA):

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

## 2. Run verification

For Hearth Forge items, follow the verification rules in [AGENTS.md](../AGENTS.md#hearth-forge-lane).
After merge, run the feature eval and focused pytest on the applicable main
commit, then run `python3 scripts/forge-hearth.py verify` with the proof for
that commit. Record any pending verification with its next step and wake source.

For the Mac checklist, when applicable, run this on David’s signed-in Mac (see [`TESTING.md`](./TESTING.md)):

```bash
~/hearth/scripts/hearth-mac-verify.sh
```

That script covers preflight, `git pull`, daemon + Ollama health, eval suites, and **two Telegram E2E turns** via `hearth-telegram-e2e.sh`.

| Where you run | What to do |
|---------------|------------|
| **Cloud agent VM** | Cannot run Mac verify or live Telegram. Mark **Mac-blocked** and assign wake source (timer / human / Mac-local agent). |
| **David’s Mac** | Run the script; paste exit code and summary into the PR. |

Do not claim Telegram or Screen Recording checks passed unless they ran on a live Mac.

## 3. Pick the next item in Product's order

Pick the first actionable item in **Product's current order**. Start it if
you can. If an item is blocked, record its next step and what will wake it in
step 4, then look at the next item in Product's order.

Use the following priorities when Product has left items unranked:

1. **Iteration velocity & tests** — CI green, eval baselines, flaky Mac verify, remove agent idle time (this doc, `ci-check-sha`, subscriptions).
2. **Reliability & fewer setup steps** — install/uninstall, onboarding drift, daemon stability, cheaper CI paths.
3. **Features** — rank by **impact ÷ effort** (user-visible value vs risk and minutes).

Keep product features on a branch until **David approves** merge.

## 4. Record the next step and wake source for every open task

For **every open task**, record who owns the next step, what they will do,
and the event or timer that will wake them. Use the task or PR notes so another
turn can pick up the work. For the next item you picked, record its wake source
there too.

| In-flight item | Wake source (pick one or combine) |
|----------------|-----------------------------------|
| PR waiting on CI | `cursor-subscriptions` **subscribe_github_ci** on the PR, or poll `ci-check-sha.sh` after a timer |
| PR waiting on review | **subscribe_github_pr** on the PR |
| Linear issue / comment | **subscribe_linear_issue** or **subscribe_linear_comment** |
| Slack coordination | **subscribe_slack_thread** or **subscribe_slack_channel** |
| Mac verify / Telegram E2E | **subscribe_timer** on David’s Mac, or human “Mac is awake” message |
| Release / appcast | **workflow_dispatch** on [`macos-app-release.yml`](../.github/workflows/macos-app-release.yml) |

If you leave a subscription active, say so in the PR or task notes.

Update **at least one** durable surface before you stop:

- PR description or a short comment: SHA checked, CI summary, Mac verify result or **Mac-blocked**, next step and wake source.
- Linear issue (if applicable): same summary + link to PR.

Use plain status lines, for example:

```text
CI @ abc1234: running
Mac verify: pending merge
Owner: Pip
Wake: subscribe_github_ci on PR #NN
Next: Check the results when Actions finishes.
```

## Quick reference

| Topic | Doc |
|-------|-----|
| CI triggers & minutes | [`ci-minutes.md`](./ci-minutes.md) |
| Mac verify steps & exit codes | [`TESTING.md`](./TESTING.md) |
| Required job names | [`ci_check_sha.py`](../hearth-nb-dev/src/hearth_nb_dev/ci_check_sha.py) |
