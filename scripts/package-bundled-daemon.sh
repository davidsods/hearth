#!/usr/bin/env bash
# Stage hearth-daemon (relocatable Python + wheels) into Hearth.app/Contents/Resources.
# Reuse: astral python-build-standalone + pip wheelhouse (see docs/build-vs-buy.md).
set -euo pipefail

APP_PATH="${1:?Usage: package-bundled-daemon.sh /path/to/Hearth.app}"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "error: package-bundled-daemon.sh requires macOS" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BUNDLE="${APP_PATH}/Contents/Resources/hearth-daemon"
PY_STANDALONE_RELEASE="${HEARTH_PYTHON_BUILD_STANDALONE_RELEASE:-20250205}"
PY312_TAG="3.12.9"

log() { printf '==> %s\n' "$*"; }

mkdir -p "${BUNDLE}/wheels" "${BUNDLE}/scripts"
rm -rf "${BUNDLE}/python-arm64" "${BUNDLE}/python-x86_64"

fetch_standalone_python() {
  local machine="$1"
  local dest_name="$2"
  local asset="cpython-${PY312_TAG}+${PY_STANDALONE_RELEASE}-${machine}-apple-darwin-install_only.tar.gz"
  local url="https://github.com/astral-sh/python-build-standalone/releases/download/${PY_STANDALONE_RELEASE}/${asset}"
  local tmp
  tmp="$(mktemp -d)"
  trap 'rm -rf "${tmp}"' RETURN
  log "Fetching ${asset}"
  curl -fsSL -o "${tmp}/py.tar.gz" "${url}"
  mkdir -p "${BUNDLE}/${dest_name}"
  tar -xzf "${tmp}/py.tar.gz" -C "${BUNDLE}/${dest_name}" --strip-components=1
}

fetch_standalone_python "aarch64" "python-arm64"
fetch_standalone_python "x86_64" "python-x86_64"

HOST_PY="$(command -v python3)"
BUILD_STAGING="$(mktemp -d)"
trap 'rm -rf "${BUILD_STAGING}"' RETURN
"${HOST_PY}" -m venv "${BUILD_STAGING}/build-venv"
PIP="${BUILD_STAGING}/build-venv/bin/pip"
PY_BUILD="${BUILD_STAGING}/build-venv/bin/python"
log "Building wheelhouse with isolated venv (${PY_BUILD})"
"${PIP}" install -q wheel
"${PIP}" wheel -w "${BUNDLE}/wheels" "${REPO_ROOT}"
for platform in macosx_12_0_arm64 macosx_12_0_x86_64; do
  "${PIP}" download -q -d "${BUNDLE}/wheels" \
    --only-binary=:all: \
    --platform "${platform}" \
    --python-version 3.12 \
    --implementation cp \
    -r <("${PY_BUILD}" -c "
import tomllib
from pathlib import Path
data = tomllib.loads(Path('${REPO_ROOT}/pyproject.toml').read_text())
for dep in data['project']['dependencies']:
    print(dep)
")
done

cp "${REPO_ROOT}/scripts/hearth-daemon-bootstrap-bundled.sh" "${BUNDLE}/scripts/"
chmod +x "${BUNDLE}/scripts/hearth-daemon-bootstrap-bundled.sh"

PLIST="${REPO_ROOT}/HearthApp/Hearth/Info.plist"
MARKETING="$("${PY_BUILD}" -c "
import plistlib
with open('${PLIST}', 'rb') as f:
    p = plistlib.load(f)
print(p['CFBundleShortVersionString'])
")"
BUILD="$("${PY_BUILD}" -c "
import plistlib
with open('${PLIST}', 'rb') as f:
    p = plistlib.load(f)
print(p['CFBundleVersion'])
")"

"${PY_BUILD}" -c "
import json
from pathlib import Path
payload = {
    'bundle_version': 1,
    'marketing_version': '${MARKETING}',
    'build_version': '${BUILD}',
    'python_version': '3.12',
    'python_build_standalone_release': '${PY_STANDALONE_RELEASE}',
}
Path('${BUNDLE}/manifest.json').write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
"

cp "${REPO_ROOT}/NOTICE" "${APP_PATH}/Contents/Resources/NOTICE"
log "NOTICE copied to ${APP_PATH}/Contents/Resources/NOTICE"

log "Bundled daemon staged at ${BUNDLE}"