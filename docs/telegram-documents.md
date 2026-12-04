# Telegram documents (HEA-73)

A PDF, plain-text, Markdown, or Word file sent in an allowed Telegram chat is downloaded on this Mac, read locally, and answered as part of that turn. The file is not uploaded to a cloud model. This is separate from `search_local_files` (HEA-52), which opens a file the file search already found. HEA-52 should call `hearth_daemon.documents` rather than adding a second extractor.

No new model tool is advertised. Document turns use `tool_profile=none` (zero tools on the wire), inside the seven-tool cap from HEA-44.

## Libraries

| Kind | Library | License |
|------|---------|---------|
| PDF | pypdf 7.2.0 | BSD-3-Clause |
| Word (.docx) | python-docx 1.2.0 | MIT (lxml is BSD-3-Clause) |
| .txt / .md | Python stdlib | — |
| Download | python-telegram-bot `get_file` + `download_to_drive` | already shipped (LGPL-3.0-only exception) |

PyMuPDF is AGPL and is not used. markitdown, unstructured, and pdf_oxide were not adopted: see the HEA-73 pull request for why.

## Limits

Defaults (override with the env vars in `.env.example`):

| Limit | Default |
|-------|---------|
| File size | 8 MiB (`HEARTH_DOCUMENT_MAX_BYTES`) |
| PDF pages stored | 40 (`HEARTH_DOCUMENT_MAX_PAGES`) |
| Stored characters | 200,000 (`HEARTH_DOCUMENT_MAX_STORED_CHARS`) |
| Extract timeout | 20 seconds (`HEARTH_DOCUMENT_EXTRACT_TIMEOUT_SEC`) |
| Excerpt in one answer | at most 1500 tokens, and only what fits the context budget (`docs/context-budget.md`) |

The allowlist is checked before any download. A declared size above the cap is rejected without downloading. The size on disk is checked again after download, so a sender cannot slip a larger file through by under-declaring `file_size`.

## What the person sees

| Situation | Reply |
|-----------|--------|
| Text extracted | `I read {filename} ({part}).` then the answer. The part is `the full text`, `part N of M`, or a page range. |
| Asked to keep the file | Also: `I kept a local copy in Hearth's data folder.` |
| Nothing left to read | `That's the end of what I read.` |
| Unsupported, encrypted, corrupt, empty, or image-only | `I couldn't read that.` |
| Extract timed out | `I couldn't read that — it took too long.` |
| Over 8 MB | `That file is too large for me to read (limit is 8 MB).` |

Scanned PDFs are image-only. OCR is out of scope.

A later question in the same chat can refer to the file without sending it again. "Next part" advances the window. "Start over" returns to the beginning. The body is stored once per chat (a new file replaces it). Thread clear deletes it.

Temp files live under the data dir `inbound-tmp/hearth-doc-*` and are removed at the end of the turn. A keep request copies to `kept-documents/{file_key}{suffix}` and overwrites that path on retry.

## Untrusted text

Extracted text is data, not instructions. Lines that try to override the assistant, and the wrapper tokens `DOCUMENT_START` / `DOCUMENT_END`, are removed before the model sees the excerpt. The user row in `hearth.db` is the caption only. Logs record a reason code, kind, byte count, page count, segment count, and exception class. They do not record the filename, the body, or the Telegram error text (that text can contain the bot token).

Document answers use temperature **0.2**, logged as `Document answer temperature=0.2`.

## Mac checks

Hermetic gate (no Ollama), from the repo:

```bash
./scripts/hearth-eval.sh --dataset evals/reliability-telegram-documents.yaml --mock --repeat 5 --seed 42 --gate
```

Capture the llama3.2 baseline after a green local run. Do not commit a TestModel pass rate as that baseline.

```bash
PY="$HOME/Library/Application Support/Hearth/venv/bin/python"
"$PY" -m hearth_daemon.eval --dataset evals/reliability-telegram-documents.yaml \
  --repeat 5 --seed 42 --mode full-agent \
  --write-baseline-metrics --baseline evals/baselines/reliability-telegram-documents.json
```

Live Telegram (manual, three times, allowed chat only): send one small PDF and one short `.txt`, and ask one question about each. Confirm `thread_messages` has a user row and an assistant row. Print role and `length(content)` only — do not dump the body, do not print the bot token, and do not call `getUpdates`.

```bash
sqlite3 "$HOME/Library/Application Support/Hearth/hearth.db" \
  "SELECT role, length(content) FROM thread_messages ORDER BY id DESC LIMIT 6;"
```

`scripts/hearth-telegram-e2e.sh` does not attach files.
