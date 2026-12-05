#!/usr/bin/env bash
# Linux CI: simulate bundled install without git clone; does not invoke gh.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}" 2>/dev/null || true' EXIT

export HOME="${WORK}/fake-home"
mkdir -p "${HOME}"

BUNDLE="${WORK}/hearth-daemon-bundle"
mkdir -p "${BUNDLE}/wheels" "${BUNDLE}/scripts"
cp "${ROOT}/scripts/hearth-daemon-bootstrap-bundled.sh" "${BUNDLE}/scripts/"
chmod +x "${BUNDLE}/scripts/hearth-daemon-bootstrap-bundled.sh"

SMOKE_VENV="${WORK}/smoke-venv"
python3 -m venv "${SMOKE_VENV}"
PIP="${SMOKE_VENV}/bin/pip"
"${PIP}" install -q wheel virtualenv
"${PIP}" wheel -w "${BUNDLE}/wheels" "${ROOT}"

mkdir -p "${BUNDLE}/python-arm64/bin" "${BUNDLE}/python-x86_64/bin"
ln -sf "$(command -v python3)" "${BUNDLE}/python-arm64/bin/python3"
ln -sf "$(command -v python3)" "${BUNDLE}/python-x86_64/bin/python3"

python3 -c "
import json
from pathlib import Path
Path('${BUNDLE}/manifest.json').write_text(json.dumps({'bundle_version': 1, 'ci_smoke': True}) + '\n')
"

SUP="${WORK}/app-support"
mkdir -p "${SUP}"

bash "${BUNDLE}/scripts/hearth-daemon-bootstrap-bundled.sh" "${BUNDLE}" "${SUP}"

"${SUP}/venv/bin/python" -m hearth_daemon --help
"${SUP}/venv/bin/python" -m hearth_daemon --version

test ! -d "${HOME}/hearth"

echo "==> bundled daemon smoke OK"