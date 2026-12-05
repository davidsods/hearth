#!/usr/bin/env bash
# HEA-123: pip-licenses allowlist for hearth-daemon and hearth-nb (isolated venvs).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

bash "${SCRIPT_DIR}/license-check.sh"
HEARTH_LICENSE_PROJECT_ROOT="${REPO_ROOT}/hearth-nb" \
  HEARTH_LICENSE_LABEL=hearth-nb \
  bash "${SCRIPT_DIR}/license-check.sh"