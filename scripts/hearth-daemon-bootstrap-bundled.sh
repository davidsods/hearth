#!/usr/bin/env bash
# Bootstrap hearth-daemon from wheels + relocatable Python inside Hearth.app Resources.
set -euo pipefail

BUNDLE_ROOT="${1:?Usage: hearth-daemon-bootstrap-bundled.sh <bundle_root> <app_support_dir>}"
APP_SUPPORT="${2:?Usage: hearth-daemon-bootstrap-bundled.sh <bundle_root> <app_support_dir>}"

VENV="${APP_SUPPORT}/venv"
WHEELS="${BUNDLE_ROOT}/wheels"
MANIFEST="${BUNDLE_ROOT}/manifest.json"

if [[ ! -f "${MANIFEST}" ]]; then
  echo "error: bundled daemon manifest missing at ${MANIFEST}" >&2
  exit 1
fi
if [[ ! -d "${WHEELS}" ]]; then
  echo "error: bundled wheels missing at ${WHEELS}" >&2
  exit 1
fi

arch="$(uname -m)"
case "${arch}" in
  arm64) PY="${BUNDLE_ROOT}/python-arm64/bin/python3" ;;
  x86_64) PY="${BUNDLE_ROOT}/python-x86_64/bin/python3" ;;
  *)
    echo "error: unsupported CPU ${arch} for bundled Hearth Python" >&2
    exit 1
    ;;
esac

if [[ ! -x "${PY}" ]]; then
  echo "error: bundled Python interpreter missing for ${arch}: ${PY}" >&2
  exit 1
fi

if [[ ! -x "${VENV}/bin/python" ]]; then
  echo "Creating virtualenv at ${VENV}"
  if ! "${PY}" -m venv "${VENV}" >/dev/null 2>&1; then
    if ! "${PY}" -m virtualenv "${VENV}" >/dev/null 2>&1; then
      echo "error: failed to create venv at ${VENV}" >&2
      exit 1
    fi
  fi
fi

# Pinned installer tools (MIT). Do not float these to latest.
"${VENV}/bin/pip" install --upgrade 'pip==26.3' 'wheel==0.48.0' >/dev/null
"${VENV}/bin/pip" install --no-index --find-links "${WHEELS}" hearth-daemon
echo "hearth-daemon ready at ${VENV}/bin/python (bundled bootstrap)"