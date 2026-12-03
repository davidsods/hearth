#!/usr/bin/env bash
# Run local Ollama eval suite (throwaway DB; does not touch production hearth.db).
# Regression gate: ./scripts/hearth-eval.sh --v2 --gate [--mock for CI smoke]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="${ROOT}/src${PYTHONPATH:+:$PYTHONPATH}"
PYTHON="${HEARTH_PYTHON:-python3}"
exec "$PYTHON" -m hearth_daemon.eval "$@"