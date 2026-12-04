# Context window and turn token budget (HEA-42)

Hearth sets Ollama `num_ctx` on a **Modelfile variant** (`hearth-llama3.2` from `llama3.2`) at install time from RAM tier. The daemon never sends per-request `num_ctx` (Ollama’s OpenAI `/v1` path ignores it).

## RAM tiers (`num_ctx`)

| Min RAM (GiB) | `num_ctx` |
|---------------|-----------|
| 48            | 32768     |
| 24            | 16384     |
| 16            | 8192      |
| below 16      | 4096      |

David’s M4 Pro (48 GiB) should receive **32768** after install/update.

## Per-turn budget rule

Each turn may use at most **80%** of `HEARTH_OLLAMA_NUM_CTX` for the combined prompt (system, tools, history, user, fetched page text, headroom).

## Token budget table (planning reserves)

These are **planning reserves** used before the model runs. Where noted, numbers were checked against Ollama `usage.input_tokens` on a short local turn (Linux CI smoke with `TestModel`; on Mac use daemon logs: `Ollama turn usage … prompt_tokens=`).

| Component | Tokens (reserve) | How measured |
|-----------|------------------|--------------|
| System prompt + dynamic blocks | 1200 | Character count of `SYSTEM_PROMPT_BASE` + typical prefs/skills/runtime blocks ÷ 4 (~4600 chars → ~1150); rounded up |
| Tool schemas (per tool) | 180 × wire count | HEA-44 caps the wire at 7 tools / ~1500 schema tokens per turn. Everyday math/units/dates and local notes/people/recall add **0** tools; see `docs/tools-status.md` |
| Memory / prefs block | 300 | Documented reserve for growing preference list |
| User turn | 150 | Typical Telegram message |
| Fetched web page (cap) | 2500 max | `cap_fetched_page_text` + byte cap in `research_web_page`. When the cap shortens a page, the daemon appends `PAGE_READ_NOTE` in code (`ensure_truncation_disclosed`) after the model runs, including after action verification, so a failed `search_web` does not skip the note. The note quotes the page's opening sentence (`lede` `split_sentences`), and the URL prompt repeats that opening next to the question. |
| Thread history (variable) | remainder | Oldest turns dropped first |
| Headroom | 200 | Safety margin under 80% cap |

**Example (48 GiB, `num_ctx=32768`, tool_profile=all, 15 tools on wire):**

- Turn budget (80%): 26,214 tokens  
- Fixed reserves (approx.): 1200 + 2700 + 300 + 150 + 2500 + 200 ≈ 7,050  
- History budget: ≈ **19,164 tokens** (trim oldest messages if estimate exceeds this)

## Inbound document excerpt (HEA-73)

A turn that is answering an attached file advertises **no tools**. The file is not placed in thread history. `document_excerpt_token_budget` uses the same system, memory, user, and headroom reserves and then caps the excerpt at **1500 tokens**. At the default `num_ctx` of 4096 that leaves **1426 tokens** (about 5704 characters). Text is stored in 4000-character segments. The reply names the part that was included (`the full text`, `part 1 of 5`, or a page range).

## Older turns (HEA-70)

When `HEARTH_THREAD_SUMMARY_ENABLED=true` and the thread's estimated tokens exceed the history budget above, Hearth does not only drop the oldest turns. It folds them into **one summary row** in `hearth.db` (`thread_summaries`, one row per chat) and keeps the most recent turns verbatim. With the flag off (default), behavior is the HEA-42 trim only.

- Packing (verbatim tail, token cap, incremental cursor) is `llm-context-budget` 0.1.0 (MIT). The summary text is Hearth's: a local model call at temperature **0.0**, or a deterministic extract of facts, decisions, and remember-requests when that call is unavailable or not grounded in the notes.
- The summary is capped at **512 tokens** (char÷4), which is inside the history budget whenever the packer runs (the packer itself needs a history budget of at least 1024 tokens; a smaller budget keeps the HEA-42 trim and stores no summary).
- The same covered prefix is not summarized again. A new prefix updates the same row. Summary text does not grow with padding that adds no new facts.
- If summarization fails, the turn uses the existing trim and does not answer as if the trimmed prefix were still known.
- The summary is local. Web search and page fetch reject arguments that contain it. It is redacted with `redact_secrets` before a model call and before it is stored.

## Logging

Per turn the daemon logs (no message content):

- Pre-call: `context_size`, `history_dropped`, tool wire stats  
- Post-call: `prompt_tokens`, `completion_tokens`, `context_size` from Ollama usage fields

## Overrides

- `HEARTH_OLLAMA_BASE_MODEL` — Modelfile `FROM` (default `llama3.2`)  
- `HEARTH_OLLAMA_MODEL` — runtime model name (default variant `hearth-llama3.2`)  
- `HEARTH_OLLAMA_SKIP_VARIANT=1` — skip variant; use base/custom name only  
- `HEARTH_OLLAMA_NUM_CTX` — written by installer; may be set manually if you manage Modelfiles yourself