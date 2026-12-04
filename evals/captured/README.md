# Captured eval drafts (HEA-95)

`hearth eval capture <trace-id> --yes` and Telegram `/badreply` write one draft per turn
into this folder. Each draft is a normal pydantic-evals case: the user message, prior
turns, the tool that should have been called, and an expected-answer check
(`require_substrings`) to edit before the case is trusted.

Review the personal data in the file. `--redact` or `/badreply redact` replaces emails,
phones, tokens, and introduced names. Saving the same trace again overwrites that file.

Promote a reviewed case into the suite it belongs in (usually
`evals/reliability-telegram-tools.yaml`) and delete the draft. Files named
`captured-*.yaml` are gitignored so a personal capture is not committed by accident.

`hea65-web-search.yaml`, `hea82-sf-weather.yaml`, and `hea83-remember-about-me.yaml` are
synthetic captures of those three failures. They contain no personal data.
