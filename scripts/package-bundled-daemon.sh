#!/usr/bin/env bash
# Stage hearth-daemon and hearth-nb into Hearth.app/Contents/Resources.
# Reuse: astral python-build-standalone (MPL-2.0 project, PSF CPython, no GPL readline/gdbm)
# plus pip's hash-checked wheelhouse (MIT). See docs/build-vs-buy.md.
# Not used: PyInstaller (GPL-2.0), Briefcase (BSD-3-Clause, replaces the Swift app),
# cx_Freeze (MIT), shiv/pex (Apache-2.0 zipapps), Nuitka (Apache-2.0 compiler).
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

stage_cloned_python() {
  local src="$1"
  local dest="$2"
  rm -rf "${dest}"
  if cp -cR "${src}" "${dest}" 2>/dev/null; then
    return 0
  fi
  cp -a "${src}" "${dest}"
}

stage_hearth_nb_bundle() {
  local nb="${APP_PATH}/Contents/Resources/hearth-nb"
  local lock="${REPO_ROOT}/hearth-nb/requirements.hashes.lock"
  local platform wheel_path="" candidate wheel_name wheel_sha
  log "Staging hearth-nb (bundled Python ${PY312_TAG} + hash-pinned wheels)"
  if [[ ! -f "${lock}" ]]; then
    echo "error: missing ${lock}" >&2
    exit 1
  fi
  mkdir -p "${nb}/wheels" "${nb}/scripts/lib"
  rm -rf "${nb}/python-arm64" "${nb}/python-x86_64"
  stage_cloned_python "${BUNDLE}/python-arm64" "${nb}/python-arm64"
  stage_cloned_python "${BUNDLE}/python-x86_64" "${nb}/python-x86_64"
  # nanobot-ai 0.4.2 publishes macosx_13 wheels. A macosx_12 target hides them.
  # Older macosx_11/12 wheels stay eligible for a macosx_13 request.
  # cryptography>=49 has no macOS x86_64 wheel, so that platform skips it and
  # the locked sdist is compiled below with the bundled CPython 3.12.
  local filtered sdist_dir sdist sdist_sha x86_py x86_venv
  filtered="$(mktemp)"
  "${PY_BUILD}" - "${lock}" "${filtered}" <<'PY'
import pathlib, sys
src, dest = sys.argv[1:]
lines = pathlib.Path(src).read_text(encoding="utf-8").splitlines(keepends=True)
out = []
i = 0
while i < len(lines):
    if lines[i].startswith("cryptography=="):
        i += 1
        while i < len(lines) and (lines[i].startswith((" ", "#")) or lines[i].strip() == ""):
            i += 1
        continue
    out.append(lines[i])
    i += 1
pathlib.Path(dest).write_text("".join(out), encoding="utf-8")
PY
  for platform in macosx_13_0_arm64 macosx_13_0_x86_64; do
    local req="${lock}"
    if [[ "${platform}" == macosx_13_0_x86_64 ]]; then
      req="${filtered}"
    fi
    log "Downloading hearth-nb wheels for ${platform}"
    "${PIP}" download -q -d "${nb}/wheels" \
      --require-hashes \
      --no-deps \
      --only-binary=:all: \
      --platform "${platform}" \
      --python-version 3.12 \
      --implementation cp \
      -r "${req}"
  done
  rm -f "${filtered}"
  log "Building cryptography for macOS x86_64 from the locked sdist"
  # pip download of an sdist builds it. Fetch the file and check the lock hash
  # before the bundled CPython 3.12 compiles it.
  sdist_dir="$(mktemp -d)"
  sdist="${sdist_dir}/cryptography-51.0.1.tar.gz"
  if ! sdist_sha="$("${PY_BUILD}" - "${lock}" "${sdist}" <<'PY'
import hashlib, json, sys, urllib.request
from pathlib import Path
lock, dest = sys.argv[1:]
allowed = set()
keep = False
for line in Path(lock).read_text(encoding="utf-8").splitlines():
    if line.startswith("cryptography=="):
        keep = True
        continue
    if keep and line[:1] not in (" ", "\t", "#") and line.strip():
        break
    if keep and "sha256:" in line:
        allowed.add(line.split("sha256:", 1)[1].split()[0])
with urllib.request.urlopen("https://pypi.org/pypi/cryptography/51.0.1/json", timeout=60) as resp:
    meta = json.load(resp)
sources = [item for item in meta["urls"] if item.get("packagetype") == "sdist"]
if len(sources) != 1:
    raise SystemExit("error: expected one cryptography sdist on PyPI")
digest = sources[0]["digests"]["sha256"]
if digest not in allowed:
    raise SystemExit("error: cryptography sdist hash is not in the lock")
urllib.request.urlretrieve(sources[0]["url"], dest)
actual = hashlib.sha256(Path(dest).read_bytes()).hexdigest()
if actual != digest:
    raise SystemExit("error: downloaded cryptography sdist hash mismatch")
print(actual)
PY
)"; then
    echo "error: could not fetch the locked cryptography sdist" >&2
    exit 1
  fi
  x86_py="${BUNDLE}/python-x86_64/bin/python3"
  if [[ ! -x "${x86_py}" ]] || ! "${x86_py}" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 1)'; then
    echo "error: bundled x86_64 CPython 3.12 missing at ${x86_py}" >&2
    exit 1
  fi
  x86_venv="$(mktemp -d)"
  "${x86_py}" -m venv "${x86_venv}"
  "${x86_venv}/bin/pip" install -q 'pip==26.3' 'wheel==0.48.0'
  "${x86_venv}/bin/pip" wheel -q --no-deps -w "${nb}/wheels" "${sdist}"
  rm -rf "${sdist_dir}" "${x86_venv}"
  found=""
  for candidate in "${nb}/wheels"/cryptography-*.whl; do
    case "${candidate}" in
      *macosx*x86_64*|*macosx*universal2*) found="${candidate}" ;;
    esac
  done
  if [[ -z "${found}" ]]; then
    echo "error: cryptography macOS x86_64 wheel was not built" >&2
    exit 1
  fi
  "${PIP}" download -q -d "${nb}/wheels" --only-binary=:all: 'pip==26.3' 'wheel==0.48.0'
  "${PIP}" wheel -q --no-deps -w "${nb}/wheels" "${REPO_ROOT}/hearth-nb"
  "${PY_BUILD}" "${REPO_ROOT}/scripts/verify_nb_wheelhouse.py" \
    --require-macos-archs \
    --cryptography-sdist-sha256 "${sdist_sha}" \
    "${lock}" "${nb}/wheels"
  cp "${REPO_ROOT}/scripts/hearth-nb-bootstrap.sh" "${nb}/scripts/"
  cp "${REPO_ROOT}/scripts/hearth-nb-bootstrap-bundled.sh" "${nb}/scripts/"
  cp "${REPO_ROOT}/scripts/hearth-sync-nb-launch-agent.sh" "${nb}/scripts/"
  cp "${REPO_ROOT}/scripts/com.hearth.nb.plist.template" "${nb}/scripts/"
  cp "${REPO_ROOT}/scripts/lib/hearth-nb-cutover-env.sh" "${nb}/scripts/lib/"
  cp "${REPO_ROOT}/scripts/lib/hearth-nb-python.sh" "${nb}/scripts/lib/"
  cp "${lock}" "${nb}/requirements.hashes.lock"
  chmod +x "${nb}/scripts/hearth-nb-bootstrap.sh" "${nb}/scripts/hearth-nb-bootstrap-bundled.sh"
  for candidate in "${nb}/wheels"/hearth_nb-*.whl; do
    if [[ -f "${candidate}" ]]; then
      if [[ -n "${wheel_path}" ]]; then
        echo "error: multiple hearth-nb wheels in ${nb}/wheels" >&2
        exit 1
      fi
      wheel_path="${candidate}"
    fi
  done
  if [[ -z "${wheel_path}" ]]; then
    echo "error: hearth-nb wheel was not built" >&2
    exit 1
  fi
  wheel_name="$(basename "${wheel_path}")"
  wheel_sha="$("${PY_BUILD}" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "${wheel_path}")"
  "${PY_BUILD}" -c "
import json
from pathlib import Path
payload = {
    'bundle_version': 1,
    'engine': 'hearth-nb',
    'python_version': '${PY312_TAG}',
    'python_build_standalone_release': '${PY_STANDALONE_RELEASE}',
    'requires_python': '>=3.11,<3.15',
    'hearth_nb_wheel': '${wheel_name}',
    'hearth_nb_wheel_sha256': '${wheel_sha}',
    'platforms': ['arm64', 'x86_64'],
}
Path('${nb}/manifest.json').write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
"
  local arch pins
  pins="$(mktemp)"
  sed -n '/^[[:alnum:]]/{ s/ \\$//; p; }' "${lock}" > "${pins}"
  for arch in arm64 x86_64; do
    "${PIP}" install --no-index --find-links "${nb}/wheels" --only-binary=:all: --no-deps --no-compile \
      --platform "macosx_13_0_${arch}" --implementation cp --python-version 3.12 \
      --target "${nb}/python-${arch}/lib/python3.12/site-packages" -r "${pins}" "${wheel_path}"
  done
  rm -f "${pins}"
  local host="${APP_PATH}/Contents/Helpers/HearthNBHost.app/Contents"
  mkdir -p "${host}/MacOS"
  plutil -create xml1 "${host}/Info.plist"
  plutil -insert CFBundleIdentifier -string com.hearth.app.nb-host "${host}/Info.plist"
  plutil -insert CFBundleExecutable -string HearthNBHost "${host}/Info.plist"
  plutil -insert CFBundlePackageType -string APPL "${host}/Info.plist"
  clang -x objective-c -fobjc-arc -arch arm64 -arch x86_64 -mmacosx-version-min=13.0 -Wall -Wextra -Werror \
    -framework Foundation "${SCRIPT_DIR}/hearth-nb-host.c" -o "${host}/MacOS/HearthNBHost"
  log "Bundled hearth-nb staged at ${nb}"
}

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
mkdir -p "${BUNDLE}/scripts/lib"
cp "${SCRIPT_DIR}/uninstall-dev.sh" "${BUNDLE}/scripts/"
cp "${SCRIPT_DIR}/lib/"{hearth-script-bootstrap,install-receipt,hearth-app-lifecycle,hearth-uninstall-lib}.sh "${BUNDLE}/scripts/lib/"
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

stage_hearth_nb_bundle

log "Bundled daemon staged at ${BUNDLE}"
