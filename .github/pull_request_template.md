## Summary

<!-- What changed and why -->

## Testing

- [ ] CI pytest (including eval schema + baseline hash)
- [ ] If this PR changes **model**, **system prompt**, **tool definitions**, or **`evals/v2.yaml`**: ran (or will run on Mac)  
  `python -m hearth_daemon.eval --v2 --repeat 5 --seed 42 --mode full-agent --check-baseline`  
  and updated **`evals/baseline.json`** (`content_hash` + metrics) when content changed