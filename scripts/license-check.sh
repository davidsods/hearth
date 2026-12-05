#!/usr/bin/env bash
# List runtime Python dependencies (direct + transitive) and enforce HEA-61 license policy.
# Uses pip-licenses on an isolated install of hearth-daemon (no custom license scanner).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PROJECT_ROOT="${HEARTH_LICENSE_PROJECT_ROOT:-${REPO_ROOT}}"
EXCEPTIONS="${REPO_ROOT}/docs/license-exceptions.yml"
LABEL="${HEARTH_LICENSE_LABEL:-hearth-daemon}"

cleanup() {
  if [[ -n "${LICENSE_VENV:-}" && "${HEARTH_LICENSE_CHECK_PYTHON:-}" == "" ]]; then
    rm -rf "${LICENSE_VENV}"
  fi
}
trap cleanup EXIT

if [[ ! -f "${EXCEPTIONS}" ]]; then
  echo "error: missing ${EXCEPTIONS}" >&2
  exit 1
fi

if [[ -n "${HEARTH_LICENSE_CHECK_PYTHON:-}" ]]; then
  PY="${HEARTH_LICENSE_CHECK_PYTHON}"
  if [[ ! -x "${PY}" ]]; then
    echo "error: HEARTH_LICENSE_CHECK_PYTHON is not executable: ${PY}" >&2
    exit 1
  fi
  PIP="$(dirname "${PY}")/pip"
else
  LICENSE_VENV="$(mktemp -d)"
  PY="${LICENSE_VENV}/bin/python"
  python3 -m venv "${LICENSE_VENV}"
  PIP="${LICENSE_VENV}/bin/pip"
  "${PIP}" install -q -U pip
fi

if [[ "${HEARTH_LICENSE_CHECK_SKIP_INSTALL:-}" != "1" ]]; then
  "${PIP}" install -q pip-licenses
  if [[ "${PROJECT_ROOT}" == "${REPO_ROOT}/hearth-nb" ]]; then
    "${PIP}" install -q --require-hashes -r "${REPO_ROOT}/hearth-nb/requirements.hashes.lock"
    "${PIP}" install -q --no-deps -e "${PROJECT_ROOT}"
    "${PIP}" install -q pytest
  else
    "${PIP}" install -q -e "${REPO_ROOT}"
  fi
fi

if ! "${PY}" -m piplicenses --version >/dev/null 2>&1; then
  echo "error: pip-licenses is not installed for ${PY}" >&2
  exit 1
fi

echo "==> Python dependencies and licenses (${LABEL})"
"${PY}" -m piplicenses --format=markdown

LICENSE_JSON="$(mktemp)"
trap 'rm -f "${LICENSE_JSON}"; cleanup' EXIT
"${PY}" -m piplicenses --format=json > "${LICENSE_JSON}"
"${PY}" "${REPO_ROOT}/scripts/license_policy_check.py" \
  --exceptions "${EXCEPTIONS}" \
  --licenses-json "${LICENSE_JSON}"