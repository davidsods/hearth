#!/usr/bin/env bash
# Prove voice setup enforces both model pins offline using local model copies (HEA-295).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="${1:-$HOME/.hearth/models}"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf -- "$WORK_DIR"' EXIT

STUB_BIN="$WORK_DIR/bin"
# Same RAM-tier rule as setup-voice-whisper.sh (HEA-283: default install is the tier model).
TIER_MODEL=ggml-base.en.bin
RAM_BYTES="$(sysctl -n hw.memsize 2>/dev/null || true)"
if [[ "$RAM_BYTES" =~ ^[1-9][0-9]*$ ]] && (( RAM_BYTES >= 24 * 1024 * 1024 * 1024 )); then
  TIER_MODEL=ggml-small.en.bin
fi
export HOME="$WORK_DIR/home" # Default model dir is $HOME/.hearth/models; a custom dir prints a pin (HEA-283).
MODEL_DIR="$HOME/.hearth/models"
mkdir -p "$STUB_BIN" "$MODEL_DIR" "$WORK_DIR/test models"

# Allow only the commands setup needs to verify local files. No brew or curl.
for utility in shasum perl rm dirname mkdir mktemp mv ls grep cat sysctl; do
  ln -s "$(command -v "$utility")" "$STUB_BIN/$utility"
done
printf '#!/bin/sh\nexit 0\n' > "$STUB_BIN/whisper-cli"
chmod +x "$STUB_BIN/whisper-cli"

run_setup() {
  PATH="$STUB_BIN" BASH_ENV= HEARTH_NB_WHISPER_MODEL_DIR="$MODEL_DIR" \
    HEARTH_NB_WHISPER_MODEL="$1" "$BASH" "$SCRIPT_DIR/setup-voice-whisper.sh"
}

run_setup_custom_dir() {
  PATH="$STUB_BIN" BASH_ENV= HEARTH_NB_WHISPER_MODEL_DIR="$WORK_DIR/test models" \
    HEARTH_NB_WHISPER_MODEL="$1" "$BASH" "$SCRIPT_DIR/setup-voice-whisper.sh"
}

for model_name in ggml-base.en.bin ggml-small.en.bin; do
  model_file="$MODEL_DIR/$model_name"
  model_override="$model_file"
  if [[ "$model_name" == "$TIER_MODEL" ]]; then
    model_override="" # Exercise the default (RAM-tier) model path as well as the override.
  fi

  printf 'tampered model\n' > "$model_file"
  if run_setup "$model_override" > "$WORK_DIR/stdout" 2> "$WORK_DIR/stderr"; then
    printf 'Tampered %s unexpectedly passed verification.\n' "$model_name" >&2
    exit 1
  fi
  if [[ ! -f "$model_file" || -s "$WORK_DIR/stdout" ]] ||
    ! grep -Fq 'SHA-256 mismatch' "$WORK_DIR/stderr"; then
    printf 'Expected %s to be refused with a SHA-256 mismatch, kept in place, and no exports.\n' "$model_name" >&2
    cat "$WORK_DIR/stderr" >&2
    exit 1
  fi

  if [[ ! -f "$SOURCE_DIR/$model_name" ]]; then
    printf 'Offline verification needs a local copy of %s in %s.\n' "$model_name" "$SOURCE_DIR" >&2
    exit 1
  fi
  cp -- "$SOURCE_DIR/$model_name" "$model_file"
  run_setup "$model_override" > "$WORK_DIR/stdout"
  grep -Fxq 'export HEARTH_NB_VOICE_ENABLED=1' "$WORK_DIR/stdout"
  if [[ -n "$model_override" ]]; then
    grep -Fxq "$(printf 'export HEARTH_NB_WHISPER_MODEL=%q' "$model_file")" "$WORK_DIR/stdout"
  elif grep -q '^export HEARTH_NB_WHISPER_MODEL=' "$WORK_DIR/stdout"; then
    printf 'Default setup printed a model export, which would override the RAM-tier preference.\n' >&2
    exit 1
  fi
  [[ -f "$model_file" ]]
  rm -f -- "$model_file"
  printf '%s refused tampered content and accepted the authentic model.\n' "$model_name"
done

printf '#!/bin/sh\nwhile [ $# -gt 0 ]; do if [ "$1" = -o ]; then out=$2; fi; shift; done\nprintf tampered-download > "$out"\n' > "$STUB_BIN/curl"
chmod +x "$STUB_BIN/curl"
for model_name in ggml-base.en.bin ggml-small.en.bin; do
  model_file="$MODEL_DIR/$model_name"
  rm -f -- "$model_file"
  if run_setup "$model_file" > "$WORK_DIR/stdout" 2> "$WORK_DIR/stderr"; then
    printf 'Tampered download of %s unexpectedly passed verification.\n' "$model_name" >&2
    exit 1
  fi
  if [[ -e "$model_file" || -s "$WORK_DIR/stdout" ]] || ! grep -Fq 'SHA-256 mismatch' "$WORK_DIR/stderr" ||
    ls -A "$MODEL_DIR" | grep -Fq ".$model_name."; then
    printf 'Expected tampered download of %s to be discarded with no staged file left.\n' "$model_name" >&2
    cat "$WORK_DIR/stderr" >&2
    exit 1
  fi
  printf 'Tampered download of %s rejected and discarded.\n' "$model_name"
done
rm -f -- "$STUB_BIN/curl"

if run_setup "$MODEL_DIR/custom.bin" > "$WORK_DIR/stdout" 2> "$WORK_DIR/stderr" ||
  [[ -s "$WORK_DIR/stdout" ]] || ! grep -Fq 'No pinned SHA-256' "$WORK_DIR/stderr"; then
  printf 'Expected an unpinned model name to fail clearly without exports.\n' >&2
  exit 1
fi
printf 'Unpinned model name rejected.\n'

# A custom HEARTH_NB_WHISPER_MODEL_DIR is not searched at runtime, so setup must print the pin.
custom_file="$WORK_DIR/test models/$TIER_MODEL"
cp -- "$SOURCE_DIR/$TIER_MODEL" "$custom_file"
run_setup_custom_dir "" > "$WORK_DIR/stdout"
grep -Fxq "$(printf 'export HEARTH_NB_WHISPER_MODEL=%q' "$custom_file")" "$WORK_DIR/stdout"
printf 'Custom model directory prints the HEARTH_NB_WHISPER_MODEL pin.\n'
