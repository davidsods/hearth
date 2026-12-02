#!/usr/bin/env bash
# Run local Ollama eval suite (throwaway DB; does not touch production hearth.db).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="${ROOT}/src${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m hearth_daemon.eval "$@"