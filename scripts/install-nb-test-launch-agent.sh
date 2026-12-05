#!/usr/bin/env bash
# Install com.hearth.nb-test for hearth-nb Telethon round trips (HEA-135).
# Never modifies com.hearth.daemon (production).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.hearth.nb-test"
PLIST_DEST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
NB_TEST_DIR="${HEARTH_NB_TEST_DIR:-${HOME}/.hearth/nb-test}"
TEMPLATE="${REPO_ROOT}/scripts/com.hearth.nb-test.plist.template"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "install-nb-test-launch-agent.sh is macOS-only." >&2
  exit 1
fi

resolve_nb_python() {
  if [[ -n "${HEARTH_NB_PYTHON:-}" && -x "${HEARTH_NB_PYTHON}" ]]; then
    echo "${HEARTH_NB_PYTHON}"
    return
  fi
  if [[ -x "${REPO_ROOT}/.venv-hearth-nb/bin/python" ]]; then
    echo "${REPO_ROOT}/.venv-hearth-nb/bin/python"
    return
  fi
  if command -v python3 >/dev/null 2>&1; then
    command -v python3
    return
  fi
  echo "Could not find a Python for hearth-nb." >&2
  exit 1
}

NB_PYTHON="$(resolve_nb_python)"
OLLAMA_BASE="${HEARTH_OLLAMA_BASE_URL:-http://127.0.0.1:11434/v1}"

mkdir -p "${NB_TEST_DIR}/logs" "${NB_TEST_DIR}/secrets"
chmod 700 "${NB_TEST_DIR}" "${NB_TEST_DIR}/secrets" 2>/dev/null || true

PRODUCTION_PLIST="${HOME}/Library/LaunchAgents/com.hearth.daemon.plist"
if [[ -f "${PRODUCTION_PLIST}" ]]; then
  BEFORE="$(cksum "${PRODUCTION_PLIST}" | awk '{print $1" "$2}')"
else
  BEFORE="missing"
fi

sed \
  -e "s|__HEARTH_NB_PYTHON__|${NB_PYTHON}|g" \
  -e "s|__HEARTH_REPO__|${REPO_ROOT}|g" \
  -e "s|__HEARTH_NB_TEST_DIR__|${NB_TEST_DIR}|g" \
  -e "s|__HEARTH_OLLAMA_BASE_URL__|${OLLAMA_BASE}|g" \
  "${TEMPLATE}" >"${PLIST_DEST}"

if [[ -f "${PRODUCTION_PLIST}" ]]; then
  AFTER="$(cksum "${PRODUCTION_PLIST}" | awk '{print $1" "$2}')"
  if [[ "${BEFORE}" != "${AFTER}" ]]; then
    echo "Refusing to continue: production plist ${PRODUCTION_PLIST} changed during install." >&2
    exit 1
  fi
fi

DOMAIN="gui/$(id -u)"
launchctl bootout "${DOMAIN}/${LABEL}" 2>/dev/null || true
launchctl bootstrap "${DOMAIN}" "${PLIST_DEST}"
launchctl kickstart -k "${DOMAIN}/${LABEL}" 2>/dev/null || true

echo "Installed ${LABEL} (data: ${NB_TEST_DIR}). Production com.hearth.daemon was not modified."