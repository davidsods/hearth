#!/usr/bin/env bash
# Bootstrap an editable hearth-daemon install into Hearth Application Support.
# Invoked by Hearth.app (or run manually during development).
set -euo pipefail

REPO_ROOT="${1:?Usage: hearth-daemon-bootstrap.sh <repo_root> <app_support_dir>}"
APP_SUPPORT="${2:?Usage: hearth-daemon-bootstrap.sh <repo_root> <app_support_dir>}"

VENV="${APP_SUPPORT}/venv"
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

if [[ ! -d "${REPO_ROOT}/src/hearth_daemon" ]]; then
  echo "error: hearth_daemon sources not found under ${REPO_ROOT}" >&2
  exit 1
fi

if [[ ! -x "${VENV}/bin/python" ]]; then
  echo "Creating virtualenv at ${VENV}"
  "${PYTHON}" -m venv "${VENV}"
fi

# Pinned installer tools (MIT). Do not float these to latest.
"${VENV}/bin/pip" install --upgrade 'pip==26.3' 'wheel==0.48.0' >/dev/null
"${VENV}/bin/pip" install -e "${REPO_ROOT}[dev]"
echo "hearth-daemon ready at ${VENV}/bin/hearth-daemon"