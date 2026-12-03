#!/usr/bin/env bash
# Latency probes for HEA-74 (cold vs warm chat + tool turns).
# Reuses eval runner timing; multi-model tables: scripts/hearth-model-bakeoff.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="${ROOT}/src${PYTHONPATH:+:$PYTHONPATH}"
PYTHON="${HEARTH_PYTHON:-python3}"

usage() {
  cat <<'EOF'
usage: hearth-latency-benchmark.sh [options]

Runs latency-chat and latency-tool probes (evals/latency-probes.yaml):
  - cold: one turn after requesting Ollama unload (keep_alive=0)
  - warm: --repeat turns with keep_alive from HEARTH_OLLAMA_KEEP_ALIVE

Options (python -m hearth_daemon.eval.latency):
  --repeat N         Warm repeats per scenario (default 5; HEA-66 standard)
  --seed N           Eval seed (default 42)
  --write-baseline   Update evals/baselines/latency-warm.json with measured p50/p95
  --baseline PATH    Baseline JSON path (default evals/baselines/latency-warm.json)
  --output FILE      Also write markdown table to FILE

Requires local Ollama and the configured HEARTH_OLLAMA_MODEL. Never reads Telegram tokens.

Example (Mac):
  HEARTH_DATA_DIR=/tmp/hearth-latency ./scripts/hearth-latency-benchmark.sh --repeat 5 --write-baseline
  ollama ps   # model should stay loaded within keep_alive window
EOF
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  usage
  exit 0
fi

exec "$PYTHON" -m hearth_daemon.eval.latency "$@"