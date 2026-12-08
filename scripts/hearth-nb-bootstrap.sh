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
if ! hearth_nb_require_python_in_range "${GUARD_PYTHON}"; then
  exit 1
fi
export PYTHONPATH="${REPO_ROOT}/hearth-nb/src${PYTHONPATH:+:${PYTHONPATH}}"
# .env stays inside this subshell. A bot token in that file must not be
# exported into this script, where the pip installs below would inherit it.
# Exit 2 is a production-token refusal. Exit 4 is a missing token file.
# Exit 5 is no token source at all. Any other failure is the interpreter.
set +e
(
  set -euo pipefail
  hearth_nb_source_dotenv_for_cutover "${APP_SUPPORT}/.env"
  "${GUARD_PYTHON}" -m hearth_nb.bootstrap_guard
)
guard_status=$?
set -e
if [[ "${guard_status}" -eq 4 ]]; then
  echo "error: hearth-nb bootstrap refused (HEARTH_NB_TOKEN_FILE is missing or empty)." >&2
  exit 1
fi
if [[ "${guard_status}" -eq 5 ]]; then
  echo "error: hearth-nb bootstrap refused (no Telegram bot token is configured)." >&2
  exit 1
fi
if [[ "${guard_status}" -eq 2 ]]; then
  echo "error: hearth-nb bootstrap refused (production Telegram token source without cutover)." >&2
  exit 1
fi
if [[ "${guard_status}" -ne 0 ]]; then
  echo "error: hearth-nb bootstrap guard could not run on ${GUARD_PYTHON} (interpreter error, not a cutover refusal)." >&2
  exit 1
fi

VENV="${APP_SUPPORT}/venv-nb"
PYTHON="${GUARD_PYTHON}"

# An existing venv whose interpreter is outside >=3.11,<3.15 is rebuilt.
# Testing -x is not enough: a leftover 3.9 venv is executable and still wrong.
if [[ -x "${VENV}/bin/python" ]]; then
  venv_ver=""
  set +e
  venv_ver="$("${VENV}/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  set -e
  if ! hearth_nb_version_in_range "${venv_ver}"; then
    echo "Replacing hearth-nb virtualenv at ${VENV} (its Python ${venv_ver:-unknown} is outside >=3.11,<3.15)." >&2
    rm -rf "${VENV}"
  fi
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
