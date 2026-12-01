#!/usr/bin/env bash
# Bootstrap an editable hearth-daemon install into Hearth Application Support.
# Invoked by Hearth.app (or run manually during development).
set -euo pipefail

REPO_ROOT="${1:?Usage: hearth-daemon-bootstrap.sh <repo_root> <app_support_dir>}"
APP_SUPPORT="${2:?Usage: hearth-daemon-bootstrap.sh <repo_root> <app_support_dir>}"

VENV="${APP_SUPPORT}/venv"
PYTHON="$(command -v python3)"

if [[ ! -d "${REPO_ROOT}/src/hearth_daemon" ]]; then
  echo "error: hearth_daemon sources not found under ${REPO_ROOT}" >&2
  exit 1
fi

if [[ ! -x "${VENV}/bin/python" ]]; then
  echo "Creating virtualenv at ${VENV}"
  "${PYTHON}" -m venv "${VENV}"
fi

"${VENV}/bin/pip" install --upgrade pip wheel >/dev/null
"${VENV}/bin/pip" install -e "${REPO_ROOT}[dev]"
echo "hearth-daemon ready at ${VENV}/bin/hearth-daemon"