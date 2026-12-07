#!/usr/bin/env bash
# HEA-57: one-time Mac setup — whisper.cpp (MIT) via Homebrew; model via Hugging Face.
set -euo pipefail
MODEL_DIR="${HEARTH_NB_WHISPER_MODEL_DIR:-$HOME/.hearth/models}"
MODEL_FILE="${HEARTH_NB_WHISPER_MODEL:-$MODEL_DIR/ggml-base.en.bin}"
MODEL_URL="https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin"
command -v brew >/dev/null || { echo "Install Homebrew first: https://brew.sh" >&2; exit 1; }
command -v whisper-cli >/dev/null || brew install whisper-cpp
mkdir -p "$MODEL_DIR"
[[ -f "$MODEL_FILE" ]] || curl -fL --retry 3 -o "$MODEL_FILE" "$MODEL_URL"
printf '\nexport HEARTH_NB_VOICE_ENABLED=1\nexport HEARTH_NB_WHISPER_MODEL="%s"\n' "$MODEL_FILE"