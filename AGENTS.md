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

1. Every new **user-facing** ticket ships behind a **default-off feature flag**. Turn the flag **on** only after the **Mac eval** and **test-bot round trips** pass.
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