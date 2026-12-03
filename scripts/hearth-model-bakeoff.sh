#!/usr/bin/env bash
# Run local Ollama model bake-off (default + poisoned-history + tool-call suites).
# Does not change the installed daemon or production HEARTH_DATA_DIR; only
# HEARTH_OLLAMA_MODEL for child eval processes.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="${ROOT}/src${PYTHONPATH:+:$PYTHONPATH}"
PYTHON="${HEARTH_PYTHON:-python3}"

usage() {
  cat <<'EOF'
usage: hearth-model-bakeoff.sh --models tagA,tagB,... [options]

Runs per-model:
  - evals/default.yaml (hermetic; skips requires_live_web)
  - evals/poisoned-history.yaml (global poisoned thread fixture)
  - evals/tool-call-accuracy.yaml (expected_tools scoring)

Options (forwarded to python -m hearth_daemon.eval.bakeoff):
  --repeat N       Per-case repeats (default 5; reliability standard)
  --seed N         Eval seed (default 42)
  --output-dir DIR Write summary.md/json and per-case JSON (default bakeoff-results)
  --baseline-model Comparison baseline (default llama3.2)
  --mock           TestModel only (no Ollama)
  --dry-run        Print plan and exit

Model selection uses HEARTH_OLLAMA_MODEL only for eval child processes.
Never reads or writes Telegram tokens or production .env in Application Support.

Example (Mac):
  ./scripts/hearth-model-bakeoff.sh --models llama3.2,mistral:7b --repeat 5
EOF
}

if [ $# -eq 0 ]; then
  usage >&2
  exit 1
fi

exec "$PYTHON" -m hearth_daemon.eval.bakeoff "$@"