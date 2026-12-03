#!/usr/bin/env bash
# Compile Telegram / preflight Swift helpers into ~/.hearth/ (macOS only).
# shellcheck disable=SC2034
set -euo pipefail

TG_SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../tg" && pwd)"
OUT_DIR="${HEARTH_TG_OUT:-$HOME/.hearth}"
mkdir -p "$OUT_DIR"

if ! command -v swiftc >/dev/null 2>&1; then
  echo "FAIL: swiftc not found (install Xcode Command Line Tools)" >&2
  exit 2
fi

build_if_stale() {
  local name="$1"
  shift
  local -a frameworks=("$@")
  local src="$TG_SRC_DIR/${name}.swift"
  local out="$OUT_DIR/$name"
  if [[ ! -f "$src" ]]; then
    echo "FAIL: missing Swift source $src" >&2
    exit 2
  fi
  if [[ -x "$out" ]] && [[ "$out" -nt "$src" ]]; then
    echo "tg-tool up-to-date: $out"
    return 0
  fi
  echo "building $out from $src"
  local -a args=(-O "$src" -o "$out")
  local fw
  for fw in "${frameworks[@]}"; do
    args+=(-framework "$fw")
  done
  if ! swiftc "${args[@]}"; then
    echo "FAIL: tg-tool build failed for ${name} (swiftc error above)" >&2
    return 1
  fi
  chmod +x "$out"
  echo "built $out"
}

hearth_build_all_tg_tools() {
  build_if_stale tg-drive AppKit ApplicationServices Vision CoreGraphics || return 1
  build_if_stale tg-ax AppKit ApplicationServices || return 1
  build_if_stale hearth-preflight AppKit ApplicationServices Vision CoreGraphics Quartz || return 1
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  hearth_build_all_tg_tools
fi