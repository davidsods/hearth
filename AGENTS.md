# Guide for coding agents

Short orientation for cloud and local agents working in **davidsods/hearth**.

## Repository layout

| Path | Purpose |
|------|---------|
| `src/hearth_daemon/` | Python daemon: agent loop, channels, tools, eval, CLI |
| `HearthApp/` | SwiftUI menu-bar app, Xcode project, LaunchAgent wiring |
| `scripts/` | Install, eval, CI helpers, Telegram round-trip entrypoints |
| `evals/` | YAML eval suites, round-trip cases, JSON baselines |
| `tests/` | Pytest (unit + hermetic `tests/e2e/`) |
| `docs/` | Product, testing, channel setup, [**merge gate**](docs/merge-gate.md) |
| `skill_packages/` | Example skill packages |

Generated module tree: [**docs/repo-map.md**](docs/repo-map.md) (regenerate with `./scripts/repo-map.sh`).

## Running tests

From repo root with a venv:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m pytest --tb=short -q
```

Focused slices:

```bash
python -m pytest tests/e2e/ -q
python -m hearth_daemon.eval --v2 --mock --gate --repeat 5   # hermetic eval smoke (no Ollama)
```

Shell/install checks (match CI):

```bash
bash -n scripts/install-dev.sh
# full parity: see .github/workflows/ci.yml install-dev-script job
```

Mac-only live checks: `docs/test-on-your-mac.md`, `make roundtrip CASES=smoke` — see `docs/telegram-roundtrip.md`.

## Open-source dependency policy

Review proposed nanobot changes using the [monthly upgrade checklist](docs/nanobot-upgrades.md).

When adding libraries or vendoring tools:

1. **Search for MIT, Apache-2.0, or BSD options first** (`docs/LICENSES.md`, `docs/build-vs-buy.md`, `pip-licenses`).
2. **Do not introduce GPL or AGPL** dependencies into the daemon, app bundle, or default install path.
3. **Name the license choice in the PR** (package, version, and why it beat alternatives).

Proprietary product code; optional extras (e.g. Telethon for round-trip only) stay out of `Hearth.app` unless explicitly packaged.

## Eval datasets

- **Feature ticket PRs (CI):** add or change a case file that names the ticket under `evals/features/heaNNN-slug.yaml` (preferred), `hearth-nb/evals/`, top-level `evals/heaNNN-*.yaml`, or `evals/roundtrip/` plus a pydantic YAML CI can run. CI runs `--mock` (daemon) or `--engine nb` hermetic eval (`--repeat 5 --seed 42`). Exempt: no `HEA-*` ticket, title `test(`/`ci(`/`docs(`/`chore(`, `[codex] SUITEFIX`, `[claude] SUITEFIX`, `HARNESS-`, or labels `no-case` / `cutover`.
- Add cases for behavior bugs per `docs/REGRESSION-EVAL-POLICY.md`.
- **Do not edit eval datasets, baselines, or expectations to make a failing case pass** unless the product behavior intentionally changed — then update docs, baseline `content_hash`, and the PR description together.
- Regression gate: `./scripts/hearth-eval.sh --dataset <yaml> --repeat 5 --seed 42 --gate` (or `--mock` when hermetic).

## Ticket and PR rules (effective 2026-12-04)

1. New non-safety user-facing features ship enabled by default once their own eval passes on current main. Features that send, spend, or change data, and other safety-path features, ship disabled by default and require Forge safety review before enabling them by default. The test copy may enable finished features only against synthetic data.
2. A ticket or PR touches **at most one** [hot file](#hot-files) and about **400 changed lines**. Split anything bigger.
   - **Cutover exception (temporary):** a PR labeled `cutover` is exempt from the ~400-line and one-hot-file limits **only when most (>50%) of its changed lines are renames or deletions** (git rename detection, `-M`). New or rewritten code in a cutover PR still counts and still splits at ~400 lines. The `Cutover guard` CI job (`scripts/ci-cutover-guard.py`) reports the split. **Expires when `src/hearth_daemon` is deleted**; remove this bullet and the guard in that PR.
3. Every merge gets its **record line** (`PR | sha | CI | eval | flag | ticket | model+fast`) plus a **test-bot smoke run within 10 minutes** (see [merge gate](docs/merge-gate.md#f-merge-record)).
4. **`src/hearth_daemon` is frozen** (hearth-nb cutover). The `Cutover guard` CI job fails any PR that changes files under `src/hearth_daemon/` unless it has the `cutover` label; under the label, deletions and moves out of hearth_daemon are the expected change. Port fixes to `hearth-nb` instead. Expires with the directory.

Use the [feature ticket template](.github/ISSUE_TEMPLATE/feature.md) on GitHub (same checklist in Linear).

## Hot files

High-conflict paths — coordinate with open PRs; **at most five open PRs** may touch these combined (`docs/merge-gate.md`):

- `src/hearth_daemon/agent.py`
- `src/hearth_daemon/turn_policy.py`
- `src/hearth_daemon/intent_router.py`
- `src/hearth_daemon/intent_router_ollama.py`
- `src/hearth_daemon/session.py`
- `src/hearth_daemon/tools/registry.py`
- `src/hearth_daemon/tools/catalog.py`
- `src/hearth_daemon/channels/telegram_adapter.py`
- `src/hearth_daemon/telegram_bot.py`
- `src/hearth_daemon/eval/runner.py`
- `evals/*.yaml`
- `evals/baselines/*.json`
- `hearth-nb/src/hearth_nb/app.py`
- `hearth-nb/src/hearth_nb/tools/registry.py`
- `hearth-nb/src/hearth_nb/turn_policy.py`
- `hearth-nb/src/hearth_nb/channels/telegram.py`
- `hearth-nb/src/hearth_nb/eval/runner.py`

## Test-bot lanes (multi-agent)

When multiple agents run Telegram round-trip tests on David's Mac in parallel, use only your assigned bot lanes (full details in `~/hearth-workers/TEST-BOT-LANES.md`; never print or commit tokens):

| Agent | Lanes | Bot handles | Env files |
| --- | --- | --- | --- |
| Pip (`rtpool`, `slots: 4`, `max_running_jobs: 3`) | `0–3` | `@hearth_test_davidsods_bot`, `@hearth_test_1..3_davidsods_bot` | `~/.hearth/test-bot.env`, `~/.hearth/test-bot-lane1..3.env` |
| Dot (`agent:dot`) | `4–5` | `@hearth_test_4_davidsods_bot`, `@hearth_test_5_davidsods_bot` | `~/.hearth/test-bot-lane4..5.env` |
| Duet (`agent:duet` / `agent:claude`) | `6–7` | `@hearth_test_6_davidsods_bot`, `@hearth_test_7_davidsods_bot` | `~/.hearth/test-bot-lane6..7.env` |

- Pass your own assigned bot IDs/env files; do not collide on lane 0.
- Respect the shared `telethon-session.lock` and keep total Mac Ollama concurrency at `<= 3`.

### Verification scope (local evals vs. live Telegram round-trips)

- **Default verification for feature tickets:** run local `feature_eval_run.py` + `pytest` on David's Mac (no live Telegram round-trip required).
- **Live Telegram round-trip tests (`rtpool`):** targeted only — run when a ticket touches Telegram transport, attachments, batching, group-chat sender rules, or Telegram approval delivery, plus a quick smoke check before releases.

## Merge and CI

Follow **[docs/merge-gate.md](docs/merge-gate.md)** for merge rules, required checks, Mac eval, Telegram round trips, and Linear status.

CI job reference: **[docs/ci-notes.md](docs/ci-notes.md)**.

After your turn: **`docs/AFTER-EVERY-TASK.md`** (CI SHA check, subscriptions, Mac verify).

## Repo map regeneration

Module docstrings drive the tree:

```bash
./scripts/repo-map.sh   # writes docs/repo-map.md via scripts/repo-map.py
```

Commit `docs/repo-map.md` when you add, remove, or rename modules under `src/`.

**Tooling note:** `scripts/repo-map.py` uses **Python stdlib only** (`ast`, `pathlib`). We skipped third-party doc extractors (e.g. Griffe, ISC) to avoid new dependencies; say so in PRs that touch the generator.

## House rules

- Never touch: src/hearth_daemon, ~/.nanobot

<!-- forge:begin -->
<!-- Generated by forge sync. Edit outside the forge:begin and forge:end lines; sync rewrites this block. -->
## Working here with Forge

Coordinate in Claude Code, Codex or Antigravity. Workers and cold readers follow their briefs.

### Flow

- Start every idea with `forge start "<idea>"`. Let Forge decide whether it is a story or a fix. Discovery for unclear ideas. Idea list when the owner defers. Forge skill for "Make it a story", "Make it a fix", "Do it later" and "Do it now".
- Leave routine builds and close checks to the runner. It drafts the plan, has it read cold and answers blocking notes until it is ready or needs the human. Recover as directed.
- In Claude Code, keep one background `forge next --wait` in the coordinator chat. Restart there after results. Wait after `No work is left.` Plain `forge next`
   shows the full list on demand.
- Follow `workers` in `forge.toml`. `forge work` and `forge next` name the builder.
- Show the story unchanged from its title up to `## For the builders`. For terminal approval, give the owner the `forge story approve <KEY>` command from `forge next` to run in their own terminal. In Claude Code, exit Plan Mode with that text as the plan. In Codex, use the printed approval line or Plan Mode question. Owner approves What changes for you and Done when. Builder details need no reapproval.
- Commit on work branches with hooks enabled. Use only `forge merge <item>` after close says Ready. Agents merge client prototypes until the default branch records accepted sign-off. Otherwise follow `merge = "agent"` or default `merge = "human"` there. Final task merge records the outcome.

### When interviewing the owner (discovery, grilling, setup)

- Ask one question at a time and wait for my answer.
- If I'm vague, push back and ask again until I give you something specific.
- Quote my own words back to me when you reflect.

Plan choice cards may group questions.

### Rules

- Recommend one option first and say why. A list alone hands the work back.
- Evidence contradicts the owner? Disagree once with the reason. Follow their decision to keep work moving.
- Name a simpler approach before building to avoid needless work.
- As coordinator, stay within scope. Test your assumptions, find the cause of failures and try another approach if the first fails.
- Ask only when the answer changes the approved outcome, authority, risk or a one-way step. Otherwise decide, record `Ruling: <what> - <why>` and continue.
- In Claude Code, Codex and Antigravity, Forge records a worker's final `Question:` and pauses work and close until you answer.
- Ask owner decisions (review or cold-read round limits, stuck workers, client sign-off, and worker questions with options) using the host's interactive question tool (`ask_question` in Antigravity, `AskUserQuestion` in Claude Code, `request_user_input` in Codex Plan Mode), or in Codex Default chat ask the owner to type `resolve <target> <choice>` without switching modes. `--resolve` verifies the recorded exchange; owners can also run `--resolve` in their own terminal or reply via `forge-slack`.
- Get owner agreement before guarding rare races or security cases. Explain failure, likelihood and cost to prevent scope creep.
- Require an explicit deployment request before Mainline Deploy setup or use, so the owner controls releases. Check installation. Install via the organization's catalog and host flow if needed. Follow its skill and wait for OAuth sign-in. Deploy only the requested app to the requested environment.
- Speak only when something merges, a failure or finding needs the human, or a decision is theirs. Lead with the essentials. Say what changed, what failed and what comes next. Add detail only if it changes the next action.
- Write replies, summaries and questions in plain English a non-native speaker understands on first read. Use everyday words like merge. Explain technical terms on first use. Agent notes and prompts are exempt. Keep numbers, uncertainty and status exact. A correlation stays a correlation, and a plan stays a plan.
- Use no IDs, hashes or jargon in questions, pull request summaries or the board, except story keys shown small beside titles on the board.
- For Forge faults, tell the person. Only after they agree, file a bug on Forge's GitHub with the Forge bug template's sections, fill every one and leave out the repo's code, names, paths and secrets.
- Put shared review rules under `## Review rules` outside Forge's block. Review reads the default branch.

### Change tests in CI

- Leave the required change tests to pull request CI. You can run focused tests to debug a problem. Keep following the existing rules for lint and type checks.
<!-- forge:end -->

## Hearth Forge lane

Use small fix items with up to five approved file paths and at most 400 added
plus removed lines outside tests and fixtures. Builders may add or update
synthetic tests and update existing shared test fixtures outside those five
paths. Record each extra path before review. Keep existing eval datasets and
baselines protected. Park items over the line cap. Run the local gate in
`scripts/forge-hearth.py` before dispatch and against the actual diff before review.

Start builds only with `python3 scripts/forge-hearth.py dispatch`. Do not run
native `forge work` directly. The repo wrapper `scripts/forge` refuses `forge work`
unless that dispatch script started it, so the three-build and shared-core locks
stay held. The Forge gate may merge a PR after a cross-family CLEAN review and
green CI on the exact head.

- Run `gh auth status --hostname github.com` before every dispatch. Stop on a
  failure or while more than five Forge-owned non-draft PRs (fix/* branches) are open. During the pilot, other pipelines' PRs do not count. At most three builds
  may run. Serialize shared-core work against Forge builds and open PRs. After the
  first shared-core PR merges, rebase the second on the new main before resuming.
- Number review rounds sequentially. Fix blocking findings and review the new
  head. Only an exact-head CLEAN review can pass the review gate, and a head
  with recorded FINDINGS cannot later be marked CLEAN.
- Classify safety work by behavior as well as paths. Keep safety and shared-core
  work on the local lane. The cross-family local reviewer applies the safety
  checklist in the dispatcher review prompt and blocks on any violation. Keep
  native Forge merge in human mode because 1.2.71 applies its merge setting
  repository-wide and its review stops differ.
- Codex `gpt-6.2-sol` uses high effort for product-code build/fix rounds and
  medium effort for review and test/eval-only work. Claude Code
  `claude-sonnet-5-5` is overflow. Disable Fast mode throughout.
- Done requires `feature_eval_run.py` with local `qwen4:35b-a3b` and focused
  pytest, both passing on a main commit containing the merged PR. A newer main
  tip invalidates past proof only if commits since that pass touched the PR's
  files or shared core. Keep verification proof attached to the verified SHA.
- Run live `rtpool` Telegram checks only for transport, attachments, batching,
  group-chat sender rules, or approval delivery, plus a quick release smoke.
  The general post-merge Telegram smoke above does not apply to this pilot.
- Use synthetic fixtures, local Ollama and focused tests. Disable live search in
  Mac tests. Leave secrets, production services, `~/.nanobot`, and existing
  eval datasets and baselines alone. Leave Linear and other agents' branches
  alone.
