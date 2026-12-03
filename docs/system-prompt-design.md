# System prompt design (HEA-38)

Hearth’s default assistant policy lives in **`prompts/system_v1.md`** and is loaded by `hearth_daemon.prompts.loader`. Version **`system_v1`** is logged on every model turn (`prompt_version=…`, `system_prompt_chars=…`).

## Four layers

| Layer | Source | Purpose |
|-------|--------|---------|
| 1 — Who it is | `system_v1.md` + dynamic **Runtime** block | Hearth on this Mac; model name from settings only — never web lookup for identity |
| 2 — What it can do | **Working tools** block from `tools/catalog.py` (HEA-39) | Only `real` tools are listed and offered on the wire |
| 3 — How to behave | `system_v1.md` | Answer directly; tools when needed; no invention; approval before send/change/delete/spend |
| 4 — Person context | **Person context** + preferences + skills | Name, timezone, durable prefs within a char budget; HEA-41 hook via `format_approved_facts_block` when present |

## Context budget (measurement)

Full Ollama context sizing and `num_ctx` tiers are **HEA-42** — this issue only measures prompt text so we can stay under a 4k default window with headroom for history and tool JSON.

| Component | How measured | Notes |
|-----------|----------------|-------|
| Static policy (`system_v1.md`) | chars in file | ~900 chars in v1 |
| Dynamic blocks (runtime, tools, person, prefs, skills) | `estimate_system_prompt_chars()` | Run in pytest |
| Tool JSON schemas | `estimate_tool_schema_chars()` in tests | Worst case: `tool_profile=all`, all real tools |
| **Total system (text only)** | static + dynamic | Logged per turn as `system_prompt_chars` |
| **Estimated tokens** | `chars / 4` | Logged as `system_prompt_tokens_est` |

**Target:** system prompt text (without user message or thread) stays below **`SYSTEM_PROMPT_CHAR_BUDGET` (6000 chars)** ≈ 1500 estimated tokens, leaving room for ~15 tool schemas and history until HEA-42 raises `num_ctx`.

## Changing the prompt

1. Edit `prompts/system_v1.md` and bump `PROMPT_VERSION` in `loader.py` when behavior changes materially.
2. Run `pytest` and the Mac eval suite (`scripts/hearth-eval.sh` or `hearth-mac-verify.sh`).
3. Note new product risk in `docs/RISKS.md` if the change increases tool misuse or context pressure.