## Summary

<!-- What changed and why -->

## Testing

- [ ] CI pytest (including eval schema + baseline hash + regression gate fixtures)
- [ ] Bug fix? Added a named regression eval case per [`docs/REGRESSION-EVAL-POLICY.md`](docs/REGRESSION-EVAL-POLICY.md) (or noted exempt in PR body)
- [ ] Reliability checklist ([`docs/RELIABILITY.md`](docs/RELIABILITY.md)): eval cases, `--repeat 5`, no new flaky cases, gate, idempotent tools, Telegram ×3 if channels touched
- [ ] If this PR changes **model**, **system prompt**, **tool definitions**, or eval datasets: ran (or will run on Mac)  
  `python -m hearth_daemon.eval --v2 --repeat 5 --seed 42 --mode full-agent --gate`  
  and updated **`evals/baselines/v2.json`** (`content_hash` + metrics) when content changed