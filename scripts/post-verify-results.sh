#!/usr/bin/env bash
# Post a ~/.hearth/roundtrip-report.json summary to a GitHub PR and/or Linear issue.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/src:${ROOT}/hearth-nb-dev/src${PYTHONPATH:+:$PYTHONPATH}"
PYTHON="${HEARTH_PYTHON:-python3}"

exec "$PYTHON" -m hearth_daemon.post_verify_results "$@"