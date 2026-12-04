# Regression eval policy (HEA-69)

Every **agent behavior bug fix** must leave behind at least one **named eval case** so the same class of failure cannot return unnoticed.

## Required for bug-fix PRs

1. Add or extend a case in `evals/*.yaml` (prefer **`evals/reliability-telegram-tools.yaml`** for Telegram/tool routing, and **`evals/reliability-telegram-documents.yaml`** for inbound files) named after the Linear ticket, e.g. `hea65_web_search_telegram_casual`.
2. Document **`metadata.source`** (ticket id, Telegram repro, or `constructed`).
3. Use **hermetic fixtures** where possible (`hermetic_search_urls`, `web_fixture_*`) — no live network in CI.
4. Run **`./scripts/hearth-eval.sh --dataset evals/reliability-telegram-tools.yaml --repeat 5 --seed 42 --gate`** on Mac after the fix, or **`--mock --gate`** in CI when cases include `mock_call_tools` / `mock_reply`.
5. Update **`evals/baselines/<suite>.json`** `content_hash` when the dataset changes.

## Exceptions (note in PR)

- Typo-only, comment-only, or docs-only changes.
- Pure infra/CI with no user-visible agent behavior change.
- Dependency bumps that do not touch prompts, routing, or tools.

Add a line in the PR body: `Regression eval exempt: <reason>`.

## CI hint

On pull requests, `scripts/ci-check-bugfix-regression-eval.py` warns when behavioral Python paths change without any `evals/` diff. It does **not** block docs-only PRs; set `BUGFIX_EVAL_EXEMPT=1` in the workflow when the PR is exempt.

## Telegram verification

When the bug involved a channel, also run **`scripts/hearth-telegram-e2e.sh`** ×3 on the Mac (see [`docs/RELIABILITY.md`](RELIABILITY.md)). Never print the bot token or call `getUpdates`.

## See also

- [`docs/RELIABILITY.md`](RELIABILITY.md) — repeat-run gate and baselines
- [`docs/EVAL-V2.md`](EVAL-V2.md) — primary `v2.yaml` suite