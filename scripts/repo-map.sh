#!/usr/bin/env bash
# Generate docs/repo-map.md (stdlib Python only; see scripts/repo-map.py).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 "$ROOT/scripts/repo-map.py" "$@"