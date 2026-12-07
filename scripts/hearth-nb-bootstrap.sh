#!/usr/bin/env bash
# Bootstrap hearth-nb into Application Support (separate venv from legacy hearth-daemon).
set -euo pipefail

REPO_ROOT="${1:?Usage: hearth-nb-bootstrap.sh <repo_root> <app_support_dir>}"
APP_SUPPORT="${2:?Usage: hearth-nb-bootstrap.sh <repo_root> <app_support_dir>}"

NB_PKG="${REPO_ROOT}/hearth-nb"
LOCK="${NB_PKG}/requirements.hashes.lock"
if [[ ! -f "${LOCK}" ]]; then
  echo "error: hearth-nb requirements lock missing at ${LOCK}" >&2
  exit 1
fi
if [[ ! -d "${NB_PKG}/src/hearth_nb" ]]; then
  echo "error: hearth_nb sources not found under ${NB_PKG}" >&2
  exit 1
fi

PYTHON_HINT_EARLY="${APP_SUPPORT}/.python-for-venv"
if [[ -f "${PYTHON_HINT_EARLY}" ]]; then
  GUARD_PYTHON="$(tr -d '[:space:]' < "${PYTHON_HINT_EARLY}")"
  if [[ ! -x "${GUARD_PYTHON}" ]]; then
    GUARD_PYTHON="$(command -v python3)"
  fi
else
  GUARD_PYTHON="$(command -v python3)"
fi
export PYTHONPATH="${REPO_ROOT}/hearth-nb/src${PYTHONPATH:+:${PYTHONPATH}}"
# shellcheck source=lib/hearth-nb-cutover-env.sh
source "${REPO_ROOT}/scripts/lib/hearth-nb-cutover-env.sh"
# Drops HEARTH_NB_CUTOVER and PATH-style overrides from .env before the guard.
hearth_nb_source_dotenv_for_cutover "${APP_SUPPORT}/.env"
if ! "${GUARD_PYTHON}" -m hearth_nb cutover bootstrap-guard; then
  echo "error: hearth-nb bootstrap refused (production Telegram token source without cutover)." >&2
  exit 1
fi

VENV="${APP_SUPPORT}/venv-nb"
PYTHON_HINT="${APP_SUPPORT}/.python-for-venv"
if [[ -f "${PYTHON_HINT}" ]]; then
  PYTHON="$(tr -d '[:space:]' < "${PYTHON_HINT}")"
  if [[ ! -x "${PYTHON}" ]]; then
    echo "warning: ${PYTHON_HINT} points to missing interpreter; falling back to python3" >&2
    PYTHON="$(command -v python3)"
  fi
else
  PYTHON="$(command -v python3)"
fi

if [[ ! -x "${VENV}/bin/python" ]]; then
  echo "Creating hearth-nb virtualenv at ${VENV}"
  "${PYTHON}" -m venv "${VENV}"
fi

# Pinned installer tools (MIT). Do not float these to latest.
"${VENV}/bin/pip" install --upgrade 'pip==26.3' 'wheel==0.48.0' >/dev/null
"${VENV}/bin/pip" install --require-hashes -r "${LOCK}"
"${VENV}/bin/pip" install --no-deps -e "${NB_PKG}"
echo "hearth-nb ready at ${VENV}/bin/python"