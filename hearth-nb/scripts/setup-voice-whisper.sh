#!/usr/bin/env bash
# HEA-57: one-time Mac setup — whisper.cpp (MIT) via Homebrew; model via Hugging Face.
set -euo pipefail
MODEL_DIR="${HEARTH_NB_WHISPER_MODEL_DIR:-$HOME/.hearth/models}"
RAM_BYTES="$(sysctl -n hw.memsize 2>/dev/null || true)"
TIER_MODEL=ggml-base.en.bin
# Match whisper_model_name_for_ram() and the HEA-46 24 GiB tier.
if [[ "$RAM_BYTES" =~ ^[1-9][0-9]*$ ]] && (( RAM_BYTES >= 24 * 1024 * 1024 * 1024 )); then
  TIER_MODEL=ggml-small.en.bin
fi
# HEA-283: install the RAM-tier model by default, matching resolve_whisper_model().
# The voice RT suites pin ggml-base.en.bin explicitly via HEARTH_NB_WHISPER_MODEL.
MODEL_FILE="${HEARTH_NB_WHISPER_MODEL:-}"
if [[ -z "$MODEL_FILE" ]]; then
  MODEL_FILE="$MODEL_DIR/$TIER_MODEL"
fi
MODEL_NAME="${MODEL_FILE##*/}"

# SHA-256 digests from the upstream Hugging Face LFS objects (HEA-295).
case "$MODEL_NAME" in
  ggml-base.en.bin) EXPECTED_SHA256=a03779c86df3323075f5e796cb2ce5029f00ec8869eee3fdfb897afe36c6d002 ;;
  ggml-small.en.bin) EXPECTED_SHA256=c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d ;;
  *)
    printf 'No pinned SHA-256 for %s. Use ggml-base.en.bin or ggml-small.en.bin.\n' "$MODEL_FILE" >&2
    exit 1
    ;;
esac

if [[ ! -f "$MODEL_FILE" && ( -e "$MODEL_FILE" || -L "$MODEL_FILE" ) ]]; then
  printf 'Expected a regular model file at %s.\n' "$MODEL_FILE" >&2
  exit 1
fi

CANDIDATE="$MODEL_FILE"
if [[ ! -f "$MODEL_FILE" ]]; then
  DEST_DIR="$(dirname -- "$MODEL_FILE")"
  mkdir -p -- "$DEST_DIR"
  TEMP_MODEL="$(mktemp -- "$DEST_DIR/.${MODEL_NAME}.XXXXXX")"
  trap 'rm -f -- "$TEMP_MODEL"' EXIT
  MODEL_URL="https://huggingface.co/ggerganov/whisper.cpp/resolve/main/$MODEL_NAME"
  curl -fL --retry 3 -o "$TEMP_MODEL" "$MODEL_URL"
  CANDIDATE="$TEMP_MODEL"
fi

SHA256_OUTPUT="$(shasum -a 256 < "$CANDIDATE")"
ACTUAL_SHA256="${SHA256_OUTPUT%% *}"
if [[ "$ACTUAL_SHA256" != "$EXPECTED_SHA256" ]]; then
  printf 'SHA-256 mismatch for %s (expected %s, got %s).\n' \
    "$MODEL_FILE" "$EXPECTED_SHA256" "$ACTUAL_SHA256" >&2
  # Only discard a download this run staged; never delete a model file that was already there.
  if [[ "$CANDIDATE" != "$MODEL_FILE" ]]; then
    rm -f -- "$CANDIDATE"
  else
    printf 'Leaving the existing file in place; remove or replace it and rerun setup.\n' >&2
  fi
  exit 1
fi

if [[ "$CANDIDATE" != "$MODEL_FILE" ]]; then
  mv -f -- "$CANDIDATE" "$MODEL_FILE"
fi

if ! command -v whisper-cli >/dev/null; then
  command -v brew >/dev/null || { echo "Install Homebrew first: https://brew.sh" >&2; exit 1; }
  brew install whisper-cpp
fi
printf 'RAM tier selects %s.\n' "$TIER_MODEL"
perl -e '
  my $bytes = -s $ARGV[0];
  defined $bytes or die "Cannot read model size: $ARGV[0]\n";
  printf "Model download size (%s): %d bytes (%.2f MiB).\n", $ARGV[1], $bytes, $bytes / 1048576;
' -- "$MODEL_FILE" "$MODEL_NAME"
printf '\nexport HEARTH_NB_VOICE_ENABLED=1\n'
# Printing a model export would pin it and override the RAM-tier preference at runtime.
if [[ -n "${HEARTH_NB_WHISPER_MODEL:-}" ]]; then
  printf 'export HEARTH_NB_WHISPER_MODEL=%q\n' "$MODEL_FILE"
elif [[ "$MODEL_DIR" != "$HOME/.hearth/models" ]]; then
  # Runtime discovery only searches ~/.hearth/models, so a custom directory must be pinned.
  printf 'export HEARTH_NB_WHISPER_MODEL=%q\n' "$MODEL_FILE"
else
  printf '# Leave HEARTH_NB_WHISPER_MODEL unset so the RAM-tier model preference applies.\n'
fi
