# HEA-41 mem0 spike (time-boxed)

**Date:** 2026-12-03  
**Package tried:** `mem0ai==2.2.1` (Apache-2.0)  
**Local model target:** Ollama `llama3.2` (per daemon default)

## What we ran

On the Linux CI agent VM, `pip install mem0ai` succeeded. Ollama was **not** available on that host, so no live extraction run against `llama3.2` was possible there. David’s Mac (daemon + Ollama) is the authoritative place to re-run extraction smoke before merge.

Static review of mem0 2.2.1 install graph and API against the HEA-41 spec:

| Spec point | mem0 2.2.1 |
|------------|------------|
| Value must appear in user’s own words + source message id/time | No first-class field; extraction is LLM JSON, not tied to `thread_messages.id` |
| Confirm when unsure (jokes / hypotheticals) | Not built-in |
| Real forget + correction history | Update/delete APIs exist but no Hearth-style supersede/hidden history |
| Single `hearth.db`, no second DB/server | **Fails:** install pulls `qdrant-client` and expects a vector store backend |
| No silent failure on small-model malformed JSON | Known risk in issue; mem0 swallows/partial-fails on bad extraction |
| Memory never leaves Mac / no cloud | Default config paths point at hosted providers unless fully reconfigured |
| ~300-token FTS/recency core block | Vector similarity, not FTS5+recency |
| Telegram edit/delete UX | N/A |

## Decision

**Do not adopt mem0** for HEA-41. Proceed with the **thin SQLite FTS5 + recency** build inside `hearth.db`, reusing `preference_value_in_user_message` (PR #36) for fabrication guards.

## Follow-up on Mac (optional)

If product wants a paper trail on hardware:

```bash
# In the Hearth venv, not added to pyproject dependencies
pip install 'mem0ai==2.2.1'
# Run one add() with Ollama config.local — expect Qdrant dependency; document JSON errors from llama3.2
```

Do **not** commit mem0 to `pyproject.toml` unless the spec changes.