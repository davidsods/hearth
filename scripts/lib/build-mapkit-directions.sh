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
else
  echo "building $OUT"
  swiftc -O "$contract_src" "$main_src" -o "$OUT" -framework MapKit -framework CoreLocation
  chmod +x "$OUT"
  echo "built $OUT"
fi

# HEA-270: run the MapKit fallback matcher unit tests (standalone swiftc binary, no XCTest).
tests_src="$SRC_DIR/MapKitFallbackMatchTests.swift"
if [[ -f "$tests_src" ]]; then
  TEST_BIN="$(mktemp -d)/mapkit-fallback-match-tests"
  swiftc -D HEA270_MATCH_TESTS "$contract_src" "$main_src" "$tests_src" -o "$TEST_BIN" -framework MapKit -framework CoreLocation
  "$TEST_BIN"
  rm -rf "$(dirname "$TEST_BIN")"
fi
