#!/usr/bin/env bash
# Compile MapKit directions helper from HearthApp sources into ~/.hearth/ (macOS only).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SRC_DIR="$ROOT/HearthApp/MapDirections"
OUT_DIR="${HEARTH_MAPKIT_OUT:-$HOME/.hearth}"
OUT="$OUT_DIR/mapkit-directions"

mkdir -p "$OUT_DIR"

if ! command -v swiftc >/dev/null 2>&1; then
  echo "FAIL: swiftc not found (install Xcode Command Line Tools)" >&2
  exit 2
fi

main_src="$SRC_DIR/mapkit-directions.swift"
contract_src="$SRC_DIR/MapDirectionsContract.swift"

if [[ ! -f "$main_src" ]] || [[ ! -f "$contract_src" ]]; then
  echo "FAIL: missing MapDirections Swift sources under $SRC_DIR" >&2
  exit 2
fi

if [[ -x "$OUT" ]] && [[ "$OUT" -nt "$main_src" ]] && [[ "$OUT" -nt "$contract_src" ]]; then
  echo "mapkit-directions up-to-date: $OUT"
  exit 0
fi

echo "building $OUT"
swiftc -O "$contract_src" "$main_src" -o "$OUT" -framework MapKit -framework CoreLocation
chmod +x "$OUT"
echo "built $OUT"