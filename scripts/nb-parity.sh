#!/usr/bin/env bash
# Run one evals/*.yaml on old and nb engines (same process/script) and print pass-rate
# delta vs pre-nb baselines. This script invokes both engines itself; do not run the old
# engine separately before or after calling it.
#
# Model selection: when HEARTH_OLLAMA_MODEL is set, that model and
# evals/baselines/pre-nb/<model>/<dataset-stem>.json are used for both runs. When unset,
# the model comes from evals/baselines/pre-nb/<dataset-stem>.json (llama3.2 reference).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

usage() {
  cat <<'EOF'
usage: nb-parity.sh --dataset evals/<suite>.yaml [options]

Runs the dataset twice (engine old, engine nb) with the same Ollama model, then
prints per-model pass-rate delta versus evals/baselines/pre-nb/<stem>.json.

Options (forwarded to both eval runs when supported):
  --repeat N    Per-case repeats (default 5)
  --seed N      Eval seed (default 42)
  --mock        TestModel smoke (both engines; no Ollama)

Pre-nb baseline files are captured in a separate PR; missing files exit 2 with a
clear message.

Example (Mac, live Ollama):
  ./scripts/nb-parity.sh --dataset evals/reliability-routing.yaml --repeat 5
EOF
}

nb_parity_python() {
  if [[ -n "${HEARTH_PYTHON:-}" ]]; then
    printf '%s\n' "$HEARTH_PYTHON"
    return
  fi
  local candidate
  for candidate in "${ROOT}/.venv-hearth-nb-eval/bin/python" "${ROOT}/.venv/bin/python" python3; do
    if [[ "$candidate" == "python3" || -x "$candidate" ]]; then
      if "$candidate" -c "import hearth_daemon.eval, hearth_nb.eval" >/dev/null 2>&1; then
        printf '%s\n' "$candidate"
        return
      fi
    fi
  done
  printf '%s\n' python3
}

extract_pass_rate() {
  local log_file=$1
  local rate
  rate="$(grep -E '^[0-9]+/[0-9]+ passed' "$log_file" | tail -1 | sed -n 's/.*(\([0-9.]*\)%).*/\1/p' || true)"
  if [[ -z "$rate" ]]; then
    echo "nb-parity: could not parse pass rate from eval output" >&2
    return 1
  fi
  awk -v r="$rate" 'BEGIN { printf "%.4f", r / 100.0 }'
}

DATASET=""
FORWARD=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    --dataset)
      DATASET="${2:-}"
      shift 2
      ;;
    *)
      FORWARD+=("$1")
      shift
      ;;
  esac
done

if [[ -z "$DATASET" ]]; then
  usage >&2
  exit 1
fi

if [[ ! -f "$DATASET" ]]; then
  echo "nb-parity: dataset not found: $DATASET" >&2
  exit 1
fi

STEM="$(basename "$DATASET" .yaml)"
STEM="${STEM%.json}"

PYTHON="$(nb_parity_python)"
export PYTHONPATH="${ROOT}/src:${ROOT}/hearth-nb/src:${ROOT}/hearth-nb-dev/src${PYTHONPATH:+:$PYTHONPATH}"

baseline_model_slug() {
  local model=$1
  printf '%s' "${model//:/-}"
}

if [[ -n "${HEARTH_OLLAMA_MODEL:-}" ]]; then
  MODEL="${HEARTH_OLLAMA_MODEL}"
  MODEL_SLUG="$(baseline_model_slug "$MODEL")"
  BASELINE="${ROOT}/evals/baselines/pre-nb/${MODEL_SLUG}/${STEM}.json"
else
  BASELINE="${ROOT}/evals/baselines/pre-nb/${STEM}.json"
  MODEL="$("$PYTHON" -c "
import json, sys
from pathlib import Path
data = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
print((data.get('environment') or {}).get('ollama_model') or 'llama3.2')
" "$BASELINE")"
fi

if [[ ! -f "$BASELINE" ]]; then
  echo "nb-parity: pre-nb baseline missing: ${BASELINE}" >&2
  echo "nb-parity: capture baselines in the pre-nb baseline PR (evals/baselines/pre-nb/)." >&2
  exit 2
fi

REPEAT=5
SEED=42
MOCK=0
args=("${FORWARD[@]}")
idx=0
while [[ $idx -lt ${#args[@]} ]]; do
  case "${args[$idx]}" in
    --repeat)
      REPEAT="${args[$((idx + 1))]:-5}"
      idx=$((idx + 2))
      ;;
    --seed)
      SEED="${args[$((idx + 1))]:-42}"
      idx=$((idx + 2))
      ;;
    --mock)
      MOCK=1
      idx=$((idx + 1))
      ;;
    *)
      idx=$((idx + 1))
      ;;
  esac
done

RUN_ARGS=(--dataset "$DATASET" --repeat "$REPEAT" --seed "$SEED" "${FORWARD[@]}")
if [[ "$MOCK" -eq 1 ]]; then
  RUN_ARGS+=(--mock)
fi

BASE_RATE="$("$PYTHON" -c "
import json, sys
from pathlib import Path
data = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
rate = (data.get('aggregate') or {}).get('pass_rate')
print('' if rate is None else rate)
" "$BASELINE")"

run_engine() {
  local engine=$1
  local log
  log="$(mktemp)"
  if [[ "$engine" == "nb" ]]; then
    HEARTH_OLLAMA_MODEL="$MODEL" "$PYTHON" -m hearth_nb.eval "${RUN_ARGS[@]}" | tee "$log"
  elif [[ -n "${HEARTH_EGRESS_LOG:-}" ]]; then
    HEARTH_OLLAMA_MODEL="$MODEL" "$PYTHON" -m hearth_nb.egress_scope wrap \
      "$PYTHON" -m hearth_daemon.eval "${RUN_ARGS[@]}" --engine old | tee "$log"
  else
    HEARTH_OLLAMA_MODEL="$MODEL" "$PYTHON" -m hearth_daemon.eval "${RUN_ARGS[@]}" --engine old | tee "$log"
  fi
  extract_pass_rate "$log"
  rm -f "$log"
}

echo "nb-parity: dataset=${DATASET} model=${MODEL} repeat=${REPEAT} seed=${SEED} baseline=${BASELINE}"
OLD_RATE="$(run_engine old)"
NB_RATE="$(run_engine nb)"

DELTA_NB_OLD="$(awk -v n="$NB_RATE" -v o="$OLD_RATE" 'BEGIN { printf "%+.4f", n - o }')"
DELTA_NB_BASE=""
DELTA_OLD_BASE=""
if [[ -n "$BASE_RATE" ]]; then
  DELTA_NB_BASE="$(awk -v n="$NB_RATE" -v b="$BASE_RATE" 'BEGIN { printf "%+.4f", n - b }')"
  DELTA_OLD_BASE="$(awk -v o="$OLD_RATE" -v b="$BASE_RATE" 'BEGIN { printf "%+.4f", o - b }')"
  printf 'model=%s pre_nb_baseline=%s old=%s (Δ vs pre-nb %s) nb=%s (Δ vs pre-nb %s) nb_vs_old=%s\n' \
    "$MODEL" "$BASE_RATE" "$OLD_RATE" "$DELTA_OLD_BASE" "$NB_RATE" "$DELTA_NB_BASE" "$DELTA_NB_OLD"
else
  printf 'model=%s pre_nb_baseline=pending old=%s nb=%s nb_vs_old=%s\n' \
    "$MODEL" "$OLD_RATE" "$NB_RATE" "$DELTA_NB_OLD"
fi