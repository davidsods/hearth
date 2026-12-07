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

# shellcheck source=lib/hearth-nb-cutover-env.sh
source "${REPO_ROOT}/scripts/lib/hearth-nb-cutover-env.sh"
PYTHON_HINT_EARLY="${APP_SUPPORT}/.python-for-venv"
PYTHON_HINT_VALUE=""
if [[ -f "${PYTHON_HINT_EARLY}" ]]; then
  PYTHON_HINT_VALUE="$(tr -d '[:space:]' < "${PYTHON_HINT_EARLY}")"
fi
# Resolved before .env is read, and only from an absolute path.
GUARD_PYTHON="$(hearth_nb_absolute_python3 "${PYTHON_HINT_VALUE}")"
export PYTHONPATH="${REPO_ROOT}/hearth-nb/src${PYTHONPATH:+:${PYTHONPATH}}"
# Drops HEARTH_NB_CUTOVER, HEARTH_NB_TEST_DAEMON, and PATH-style overrides before the guard.
hearth_nb_source_dotenv_for_cutover "${APP_SUPPORT}/.env"
# Exit 2 is a cutover refusal. Any other failure is the interpreter (old Python,
# a missing standard-library import), not a refusal.
set +e
"${GUARD_PYTHON}" -m hearth_nb.bootstrap_guard
guard_status=$?
set -e
if [[ "${guard_status}" -eq 2 ]]; then
  echo "error: hearth-nb bootstrap refused (production Telegram token source without cutover)." >&2
  exit 1
fi
if [[ "${guard_status}" -ne 0 ]]; then
  echo "error: hearth-nb bootstrap guard could not run on ${GUARD_PYTHON} (interpreter error, not a cutover refusal)." >&2
  exit 1
fi

VENV="${APP_SUPPORT}/venv-nb"
PYTHON="$(hearth_nb_absolute_python3 "${PYTHON_HINT_VALUE}")"

if [[ ! -x "${VENV}/bin/python" ]]; then
  echo "Creating hearth-nb virtualenv at ${VENV}"
  "${PYTHON}" -m venv "${VENV}"
fi

# Pinned installer tools (MIT). Do not float these to latest.
"${VENV}/bin/pip" install --upgrade 'pip==26.3' 'wheel==0.48.0' >/dev/null
"${VENV}/bin/pip" install --require-hashes -r "${LOCK}"
"${VENV}/bin/pip" install --no-deps -e "${NB_PKG}"
echo "hearth-nb ready at ${VENV}/bin/python"