# Voice note fixtures (HEA-254 / HEA-57)

Small OGG/Opus files for live Telegram round-trip cases (`evals/roundtrip/voice.yaml`).
Audio is synthetic (system TTS or generated silence/noise). No real human voices are
committed.

| File | Purpose |
|------|---------|
| `two_plus_two.ogg` | Clear speech: “what's two plus two” |
| `silence.ogg` | Near-silent clip |
| `noise.ogg` | White noise (unclear audio) |

Regenerate on a Mac with `say` and [ffmpeg](https://ffmpeg.org/) installed:

```bash
python3 evals/fixtures/voice/generate_fixtures.py
```

CI relies on the committed OGG bytes; the script is optional maintenance tooling.
ffmpeg is LGPL (not linked into Hearth). macOS `say` is a host tool only.