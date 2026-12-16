#!/usr/bin/env bash
# Linux CI: build a hearth-nb wheelhouse, bootstrap it offline, check Python.
# Does not start Telegram and does not call gh.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}" 2>/dev/null || true' EXIT

export HOME="${WORK}/fake-home"
mkdir -p "${HOME}"
unset HEARTH_TELEGRAM_BOT_TOKEN || true
unset HEARTH_NB_CUTOVER || true
unset HEARTH_NB_TOKEN_FILE || true
unset HEARTH_NB_TEST_DAEMON || true
unset HEARTH_NB_MAIL_FIXTURE || true
unset HEARTH_NB_RESEARCH_FIXTURE || true

BUNDLE="${WORK}/hearth-nb-bundle"
mkdir -p "${BUNDLE}/wheels" "${BUNDLE}/scripts/lib" \
  "${BUNDLE}/python-arm64/bin" "${BUNDLE}/python-x86_64/bin"

HOST_PY="$(command -v python3)"
ln -sfn "${HOST_PY}" "${BUNDLE}/python-arm64/bin/python3"
ln -sfn "${HOST_PY}" "${BUNDLE}/python-x86_64/bin/python3"

cp "${ROOT}/scripts/hearth-nb-bootstrap-bundled.sh" "${BUNDLE}/scripts/"
cp "${ROOT}/scripts/hearth-nb-bootstrap.sh" "${BUNDLE}/scripts/"
cp "${ROOT}/scripts/com.hearth.nb.plist.template" "${BUNDLE}/scripts/"
cp "${ROOT}/scripts/lib/hearth-nb-cutover-env.sh" "${BUNDLE}/scripts/lib/"
cp "${ROOT}/scripts/lib/hearth-nb-python.sh" "${BUNDLE}/scripts/lib/"
cp "${ROOT}/hearth-nb/requirements.hashes.lock" "${BUNDLE}/requirements.hashes.lock"
chmod +x "${BUNDLE}/scripts/hearth-nb-bootstrap-bundled.sh" "${BUNDLE}/scripts/hearth-nb-bootstrap.sh"

if grep -q 'command -v' "${BUNDLE}/scripts/hearth-nb-bootstrap-bundled.sh"; then
  echo "error: bundled nb bootstrap must not search PATH for Python" >&2
  exit 1
fi

BUILD_VENV="${WORK}/build-venv"
python3 -m venv "${BUILD_VENV}"
PIP="${BUILD_VENV}/bin/pip"
PY_BUILD="${BUILD_VENV}/bin/python"
"${PIP}" install -q 'pip==26.3' 'wheel==0.48.0'
echo "==> downloading hash-pinned hearth-nb wheels"
"${PIP}" download -q -d "${BUNDLE}/wheels" \
  --require-hashes \
  --only-binary=:all: \
  -r "${ROOT}/hearth-nb/requirements.hashes.lock"
"${PIP}" download -q -d "${BUNDLE}/wheels" --only-binary=:all: 'pip==26.3' 'wheel==0.48.0'
"${PIP}" wheel -q --no-deps -w "${BUNDLE}/wheels" "${ROOT}/hearth-nb"
"${PY_BUILD}" "${ROOT}/scripts/verify_nb_wheelhouse.py" \
  "${ROOT}/hearth-nb/requirements.hashes.lock" "${BUNDLE}/wheels"

WHEEL_PATH=""
for candidate in "${BUNDLE}/wheels"/hearth_nb-*.whl; do
  if [[ -f "${candidate}" ]]; then
    WHEEL_PATH="${candidate}"
  fi
done
if [[ -z "${WHEEL_PATH}" ]]; then
  echo "error: hearth-nb wheel missing" >&2
  exit 1
fi
WHEEL_NAME="$(basename "${WHEEL_PATH}")"
WHEEL_SHA="$("${PY_BUILD}" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "${WHEEL_PATH}")"
"${PY_BUILD}" -c "
import json, sys
from pathlib import Path
payload = {
    'bundle_version': 1,
    'engine': 'hearth-nb',
    'python_version': '3.12.9',
    'requires_python': '>=3.11,<3.15',
    'hearth_nb_wheel': sys.argv[1],
    'hearth_nb_wheel_sha256': sys.argv[2],
    'ci_smoke': True,
}
Path(sys.argv[3]).write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
" "${WHEEL_NAME}" "${WHEEL_SHA}" "${BUNDLE}/manifest.json"

SUP="${WORK}/app-support"
mkdir -p "${SUP}"
# Bootstrap refuses when no token source exists. This is not a real token and
# is not logged. The guard only checks that a test source is present.
mkdir -p "${HOME}/.hearth"
printf '%s\n' 'HEARTH_TELEGRAM_BOT_TOKEN=ci-smoke-not-a-token' > "${HOME}/.hearth/test-bot.env"
chmod 600 "${HOME}/.hearth/test-bot.env"

# A dead index makes a forgotten --no-index fail closed.
export PIP_INDEX_URL="http://127.0.0.1:9/simple"
export PIP_DISABLE_PIP_VERSION_CHECK=1
bash "${BUNDLE}/scripts/hearth-nb-bootstrap-bundled.sh" "${BUNDLE}" "${SUP}"

RECORDED="$(tr -d '[:space:]' < "${SUP}/venv-nb/.hearth-bundled-python")"
case "${RECORDED}" in
  "${BUNDLE}/"*) ;;
  *)
    echo "error: bootstrap python was not the bundled interpreter: ${RECORDED}" >&2
    exit 1
    ;;
esac
case "${RECORDED}" in
  /opt/homebrew/*|/usr/local/Cellar/*)
    echo "error: bootstrap used Homebrew Python: ${RECORDED}" >&2
    exit 1
    ;;
esac

NB_PY="${SUP}/venv-nb/bin/python"
VERSION="$("${NB_PY}" -m hearth_nb --version)"
test "${VERSION}" = "0.1.0"
export HEARTH_DATA_DIR="${SUP}/data"
mkdir -p "${HEARTH_DATA_DIR}/nb"
MOCK_PORT="$("${PY_BUILD}" -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()')"
"${PY_BUILD}" -c "
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path == '/api/tags':
            self.send_response(200); self.end_headers()
            self.wfile.write(b'{\"models\":[{\"name\":\"test\"}]}')
        else:
            self.send_response(404); self.end_headers()
srv = HTTPServer(('127.0.0.1', ${MOCK_PORT}), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
import time; time.sleep(30)
" &
MOCK_PID=$!
trap 'kill "${MOCK_PID}" 2>/dev/null || true' EXIT
printf '%s\n' \
  "HEARTH_OLLAMA_BASE_URL=http://127.0.0.1:${MOCK_PORT}/v1" \
  "HEARTH_OLLAMA_MODEL=test" \
  >> "${SUP}/.env"
export HEARTH_OLLAMA_BASE_URL="http://127.0.0.1:${MOCK_PORT}/v1"
export HEARTH_OLLAMA_MODEL=test
HEARTH_DATA_DIR="${SUP}/data" "${NB_PY}" -m hearth_nb doctor | grep -q '"ok": true'
"${NB_PY}" -c 'import sys; v=sys.version_info[:2]; raise SystemExit(0 if (3, 11) <= v < (3, 15) else 1)'

test ! -d "${HOME}/hearth"
echo "==> bundled hearth-nb smoke OK"
