# CI notes

What GitHub Actions runs for **davidsods/hearth**, how to read skipped jobs, and how to retrigger workflows.

Minute budget and trigger table: [ci-minutes.md](./ci-minutes.md).

## Workflows

| Workflow file | `name:` in UI | When it runs |
|---------------|---------------|--------------|
| `.github/workflows/ci.yml` | **CI** | Non-draft PRs (all paths, including `docs/**` and `**/*.md`) and pushes to `main` outside `paths-ignore` on push only |
| `.github/workflows/macos-build.yml` | **macOS build (Hearth.app)** | Same path rules as CI for PRs/push; also `workflow_dispatch` |
| `.github/workflows/macos-app-release.yml` | **macOS app release** | **`workflow_dispatch` only** (not on every tag push) |

Draft PRs skip jobs that gate on `draft == false`. **Pull requests** always run the required **CI** jobs (`Python tests (pytest)` and `install/uninstall scripts (bash -n, shellcheck)`), including docs-only changes. On **push to `main`**, docs-only commits may still skip workflows via `paths-ignore`; that does not apply to PRs.

## Forge verification and ready PRs (Dec 31, 2026)

### Dispatcher checks and shared-core merges

- The dispatcher, verifier, and agent pytest commands attempt to raise the open-file
  limit to 8192. HEA-762 and HEA-819 can retry the quit-drafts test outside the outer
  Seatbelt profile. The dispatcher backs off recorded queue waits without launching
  builders and excludes generated `docs/flags.md` from its overlap checks and the
  Forge file queue.
- `forge fix start` and `forge fix amend` normalize `why`, `done`, and `because`
  to one line. The worker brief retains the full multiline focused pytest
  guidance. If `forge fix start` reports a usage or argument error, the
  dispatcher sends one `forge-down` alert per dispatcher version and error
  signature. Affected tickets stay eligible for dispatch after a five-minute
  deferral.
- Every Forge pytest invocation passes a unique `--basetemp` under its worktree
  or verification scratch directory. Forge cleans it up after the run, including
  retries and main-baseline checks.
- Forge reserves shared-core merge time only after local checks, an independent
  CLEAN review of the exact head, and green CI. A failed rebase, conflict merge,
  local check, review, CI check, or merge gate releases the reservation. A
  continuous deferral of 30 minutes or a single deferral of at least 30 minutes
  also releases it.
- If a clean rebase passes the diff gate but fails the feature-case check or
  focused pytest, Forge runs its normal local fix round on the rebased tree. A
  passing fix is pushed with a lease pinned to the previous PR head and gets
  fresh review and CI. A failed fix restores the pre-rebase checkpoint and
  backs off.
- When a Forge PR is behind current `origin/main` and every failed, cancelled,
  or timed-out check is a pytest check, Forge runs the reported failing tests on
  main. If every reported test passes there, Forge tries a rebase with the usual
  local checks and sends the new head through review and CI. Other CI failures
  continue through the local fix round.
- The dispatcher and gate use `--safety safety` for safety tickets. The former
  `--safety architecture` spelling is accepted for in-flight workers and
  normalized to `safety`.
- Post-merge verification and re-verification run on the current `origin/main`
  commit once it contains the PR's merge commit. Proof records `verified_sha`
  alongside `merge_sha`. The merge diff still determines ticket-specific
  inputs, and the untouched-files main-baseline waiver still applies.

### Verification isolation and ready slots

- Forge runs focused post-merge pytest under the loopback-only Seatbelt profile.
  Allowlisted tests can retry without the outer profile when macOS blocks nested
  Seatbelt profiles or fixture-only Apple events. The HEA-672 browser install
  test stays under Seatbelt because its online Python subprocess has no inner
  network sandbox. Allowlisted retries use scratch homes, temp directories and
  caches, loopback-only proxies, and a Python isolation guard.
- Forge snapshots the real Playwright cache, Hearth application support, and
  `Hearth*.app` under `/Applications` and `~/Applications` before and after each
  allowlisted retry. Changes fail verification and appear in `proof.json`.
  The only Hearth application-support exclusions are the heartbeat files
  `logs/hearth-daemon.stderr.log`, `data/launchd-snapshot-history.json`, and `data/runtime-status.json`.
- After retries, Forge can waive an exact failing node from an untouched test
  file if it also fails on `origin/main` under the same verification sandbox.
  If main already contains the ticket, the failure must also reproduce on
  pre-merge main. Results are cached by SHA under a file lock. Proof records
  each waiver, and a failed tripwire blocks all waivers.
- Five ready Forge PRs and three concurrent local and Grok builds have separate
  limits. After three completed review rounds without valid CLEAN at the current
  head, a ready PR returns to draft and continues rebases, fixes, checks, and
  reviews. Review rounds are unlimited. Forge promotes the oldest exact-head
  CLEAN drafts into available ready slots so required CI and merge can proceed.

## CI (`ci.yml`) jobs

### `install/uninstall scripts (bash -n, shellcheck)`

- **`bash -n`** on install, uninstall, eval, e2e, and lib scripts listed in the workflow.
- **`shellcheck --severity=error`** on the core install/uninstall and helper scripts.
- **Dry runs**: `HEARTH_INSTALL_DRY_RUN=1` / `HEARTH_UNINSTALL_DRY_RUN=1` for checkout and piped `bash < script` paths (matches `gh api | bash` install).

Required check on `main`; see [merge-gate.md](./merge-gate.md).

### `Python tests (pytest)`

- `pip install -e ".[dev]"`.
- **Bundled daemon smoke**: `scripts/ci-bundled-daemon-smoke.sh`.
- **NOTICE**: `scripts/ci-verify-notice-packaging.sh`.
- **Eval regression fixtures** (no Ollama): targeted pytest files for gate, reliability metrics, regression policy, mock per-case.
- **Bug-fix hint**: `scripts/ci-check-bugfix-regression-eval.py` (warn-only; uses base SHA on PRs).
- **Full suite**: `python -m pytest --tb=short -q`.

### `hearth-nb tests (pytest)` — use-case acceptance (HEA-182)

After the hash-pinned hearth-nb pytest step, **`pytest -m acceptance`** loads [hearth-nb/acceptance/registry.yaml](../hearth-nb/acceptance/registry.yaml). The job fails when a registered use case has no scenario. The log prints pass, fail, and gap per use case. `engine_supported: false` is a gap, not a pass.

Required check on `main`.

### `Python dependency licenses (supply chain)`

- `bash scripts/license-check-all.sh` — isolated venv per package; **`pip-licenses`** JSON + `scripts/license_policy_check.py` allowlist (HEA-123).
- Policy and named exceptions: [`docs/license-exceptions.yml`](license-exceptions.yml).

Required check on `main`.

### `Privacy egress gate (hearth-nb + mock eval)`

- Warms **tiktoken** `cl100k_base` into `${{ runner.temp }}/tiktoken-cache` (network allowed only in that step).
- Installs **hearth-daemon** and **hearth-nb**; runs `scripts/ci_egress_privacy_gate.py` with `TIKTOKEN_CACHE_DIR` set.
- Sets **`HEARTH_EGRESS_LOG`** and the HEA-129 audit hook; fake loopback Ollama for hearth-nb chat, one **`python -m hearth_daemon.eval --mock`** case, and one full nb-engine web case: **`python -m hearth_nb.eval --engine nb --dataset evals/default.yaml --case web-search-with-sources --repeat 1`** (no TestModel; real nb web tools + hermetic fixtures). Summarize runs with **`HEARTH_EGRESS_EVAL_MODE=1`** so any logged non-loopback host fails.
- Fails if `python -m hearth_daemon.egress summarize` reports destinations other than `127.0.0.1:11434` or `::1:11434`.

Required check on `main`.

## macOS build (`macos-build.yml`) jobs

### `Detect macOS build inputs`

Ubuntu job using **dorny/paths-filter** for `HearthApp/**`, `scripts/tg/**`, macOS workflow files, etc. Sets:

- `macos_paths` — whether Swift/app paths changed.
- `real_macos` — whether to bill a **macos-15-intel** runner.

`real_macos=true` on: push to `main` with app paths, `workflow_dispatch`, or PR labeled **`build-mac`**. Ordinary PRs (including **`cursor[bot]`** without `build-mac`) get `real_macos=false`.

### `Xcode Release build (adhoc)` — real macOS

Runs only when `real_macos == true`:

- Build `scripts/tg` Swift helpers (`build-tg-tools.sh`).
- **xcodebuild test** (HearthTests) and **Release** build.
- **Package** daemon into `Hearth.app`, zip adhoc artifact.

### `Xcode Release build (adhoc)` — Ubuntu stub (expected skip on most PRs)

Same **check name** as the real job, but runs on **ubuntu-latest** when `real_macos != true`.

This is the **expected outcome** for typical daemon/docs/tooling PRs: the stub prints that macOS was deferred and runs a cheap NOTICE check. Branch protection still sees a green **Xcode Release build (adhoc)** without spending macOS minutes.

Do **not** treat the stub as a failed macOS compile — label **`build-mac`** when you need a real Xcode build before merge.

## macOS app release (`macos-app-release.yml`)

Manual release pipeline (signing, notarization, appcast). Not part of everyday PR gates.

## Retrigger CI

When a workflow should run but did not (wrong draft state, transient GitHub skip, or you need a fresh run on the same diff):

```bash
git commit --allow-empty -m "ci: retrigger workflows"
git push
```

Check status for a commit:

```bash
scripts/ci-check-sha.sh <sha>
```

Interpretation: `docs/AFTER-EVERY-TASK.md` and `hearth-nb-dev/src/hearth_nb_dev/ci_check_sha.py`.

## Required checks summary

| Check name | Workflow | Typical PR |
|------------|----------|------------|
| `Python tests (pytest)` | CI | Ubuntu, ~5–15 min |
| `install/uninstall scripts (bash -n, shellcheck)` | CI | Ubuntu, ~3–8 min |
| `Xcode Release build (adhoc)` | macOS build | **Ubuntu stub** unless `build-mac` / push main app paths |

See [merge-gate.md](./merge-gate.md) for merge policy using these checks.
