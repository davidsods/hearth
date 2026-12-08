#!/usr/bin/env bash
# Verify required GitHub Actions jobs for a commit (pytest, shellcheck, macOS build).
# Requires: gh auth login. Usage: scripts/ci-check-sha.sh <sha> [--wait MINUTES]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/src:${ROOT}/hearth-nb-dev/src${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m hearth_daemon.ci_check_sha "$@"