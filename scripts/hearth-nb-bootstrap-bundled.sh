#!/usr/bin/env bash
# Install hearth-nb offline into Application Support/venv-nb.
# The interpreter is the bundled python-build-standalone 3.12.9 only.
# Never Homebrew, never PATH python, never .python-for-venv.
set -euo pipefail

BUNDLE_ROOT="${1:?Usage: hearth-nb-bootstrap-bundled.sh <bundle_root> <app_support_dir>}"
APP_SUPPORT="${2:?Usage: hearth-nb-bootstrap-bundled.sh <bundle_root> <app_support_dir>}"

VENV="${APP_SUPPORT}/venv-nb"
WHEELS="${BUNDLE_ROOT}/wheels"
MANIFEST="${BUNDLE_ROOT}/manifest.json"
LOCK="${BUNDLE_ROOT}/requirements.hashes.lock"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ ! -f "${MANIFEST}" ]]; then
  echo "error: bundled hearth-nb manifest missing at ${MANIFEST}" >&2
  exit 1
fi
if [[ ! -d "${WHEELS}" ]]; then
  echo "error: bundled hearth-nb wheels missing at ${WHEELS}" >&2
  exit 1
fi
if [[ ! -f "${LOCK}" ]]; then
  echo "error: bundled hearth-nb lock missing at ${LOCK}" >&2
  exit 1
fi

arch="$(uname -m)"
case "${arch}" in
  arm64|aarch64) PY="${BUNDLE_ROOT}/python-arm64/bin/python3" ;;
  x86_64|amd64) PY="${BUNDLE_ROOT}/python-x86_64/bin/python3" ;;
  *)
    echo "error: unsupported CPU ${arch} for bundled hearth-nb Python" >&2
    exit 1
    ;;
esac

case "${PY}" in
  "${BUNDLE_ROOT}/"*) ;;
  *)
    echo "error: refusing Python outside the bundled hearth-nb root: ${PY}" >&2
    exit 1
    ;;
esac
case "${PY}" in
  /opt/homebrew/*|/usr/local/Homebrew/*|/usr/local/Cellar/*)
    echo "error: refusing Homebrew Python for venv-nb" >&2
    exit 1
    ;;
esac
if [[ ! -x "${PY}" ]]; then
  echo "error: bundled Python interpreter missing: ${PY}" >&2
  exit 1
fi

# shellcheck source=lib/hearth-nb-python.sh
source "${SCRIPT_DIR}/lib/hearth-nb-python.sh"
hearth_nb_require_venv_root "${VENV}"
hearth_nb_require_python "${PY}"

"${PY}" -c '
import hashlib, json, pathlib, sys
manifest = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
wheel = pathlib.Path(sys.argv[2]) / manifest["hearth_nb_wheel"]
digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
if digest != manifest["hearth_nb_wheel_sha256"]:
    raise SystemExit("error: hearth-nb wheel hash mismatch")
' "${MANIFEST}" "${WHEELS}"

mkdir -p "${APP_SUPPORT}"
if [[ ! -x "${VENV}/bin/python" ]]; then
  echo "Creating hearth-nb virtualenv at ${VENV}"
  if ! "${PY}" -m venv "${VENV}" >/dev/null 2>&1; then
    echo "error: failed to create venv-nb at ${VENV} with bundled Python ${PY}" >&2
    exit 1
  fi
fi

export PIP_DISABLE_PIP_VERSION_CHECK=1
# Offline. pip and wheel are pinned (MIT) and staged in the wheelhouse.
"${VENV}/bin/python" -m pip install --no-index --find-links "${WHEELS}" 'pip==26.3' 'wheel==0.48.0'
"${VENV}/bin/python" -m pip install --no-index --find-links "${WHEELS}" --require-hashes -r "${LOCK}"
"${VENV}/bin/python" -m pip install --no-index --find-links "${WHEELS}" --only-binary=:all: --no-deps hearth-nb

hearth_nb_remove_stale_action_fixture "${VENV}"

# shellcheck source=lib/hearth-nb-cutover-env.sh
source "${SCRIPT_DIR}/lib/hearth-nb-cutover-env.sh"
set +e
(
  set -euo pipefail
  hearth_nb_source_dotenv_for_cutover "${APP_SUPPORT}/.env"
  "${VENV}/bin/python" -m hearth_nb cutover bootstrap-guard
)
guard_status=$?
set -e
if [[ "${guard_status}" -ne 0 ]]; then
  echo "error: hearth-nb bootstrap refused (production Telegram token source without cutover)." >&2
  exit 1
fi

printf '%s\n' "${PY}" > "${VENV}/.hearth-bundled-python"
echo "hearth-nb ready at ${VENV}/bin/python (bundled bootstrap)"
