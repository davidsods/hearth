#!/usr/bin/env bash
# HEA-260 opt-in Mac login-keychain probe (synthetic values only).
# Not run in CI. Requires macOS and HEARTH_KEYCHAIN_LIVE=1.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "hearth-nb-keychain-live-probe: macOS only" >&2
  exit 1
fi

if [[ "${HEARTH_KEYCHAIN_LIVE:-}" != "1" ]]; then
  echo "Set HEARTH_KEYCHAIN_LIVE=1 to run this probe (synthetic values only; not for CI)." >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="${REPO_ROOT}:${REPO_ROOT}/hearth-nb/src${PYTHONPATH:+:${PYTHONPATH}}"

NB_PY="${HEARTH_NB_PYTHON:-}"
if [[ -z "${NB_PY}" ]]; then
  if [[ -n "${VIRTUAL_ENV:-}" && -x "${VIRTUAL_ENV}/bin/python" ]]; then
    NB_PY="${VIRTUAL_ENV}/bin/python"
  else
    NB_PY="$(command -v python3)"
  fi
fi

echo "Using interpreter: ${NB_PY}"
echo "Running opt-in pytest live keychain module (no secret values printed)..."
exec "${NB_PY}" -m pytest hearth-nb/tests/test_hearth_nb_keychain_live.py -q "$@"