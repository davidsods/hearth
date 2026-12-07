#!/usr/bin/env bash
# Point com.hearth.nb at venv-nb and unload com.hearth.daemon.
# The app rewrites the launch wrapper if this copy drifts; the safety lines match DaemonManager.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "error: hearth-nb LaunchAgent sync requires macOS" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUP="${HEARTH_APP_SUPPORT:-${HOME}/Library/Application Support/Hearth}"
NB_PY="${SUP}/venv-nb/bin/python"
LABEL="com.hearth.nb"
LEGACY_LABEL="com.hearth.daemon"
DATA_DIR="${SUP}/data/nb"
LOGS="${SUP}/logs"
BIN="${SUP}/bin"
WRAPPER="${BIN}/hearth-nb-launch"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
TEMPLATE="${SCRIPT_DIR}/com.hearth.nb.plist.template"
LOAD="${HEARTH_SYNC_LAUNCH_AGENT_LOAD:-1}"

if [[ ! -x "${NB_PY}" ]]; then
  echo "error: venv-nb python missing at ${NB_PY}" >&2
  exit 1
fi
if [[ ! -f "${TEMPLATE}" ]]; then
  echo "error: missing ${TEMPLATE}" >&2
  exit 1
fi

mkdir -p "${BIN}" "${DATA_DIR}" "${LOGS}" "${HOME}/Library/LaunchAgents"

if [[ ! -x "${WRAPPER}" ]]; then
  cat > "${WRAPPER}" <<'EOF'
#!/bin/bash
set -euo pipefail
SUP="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -f "${SUP}/.env" ]]; then
  _hearth_saw_ok=0
  _hearth_line=""
  while IFS= read -r _hearth_line || [[ -n "${_hearth_line}" ]]; do
    if [[ "${_hearth_saw_ok}" -eq 0 ]]; then
      [[ "${_hearth_line}" == "HEARTH_DOTENV_IMPORT_OK=1" ]] || exit 1
      _hearth_saw_ok=1
      continue
    fi
    [[ "${_hearth_line}" == *=* ]] || continue
    _hearth_key="${_hearth_line%%=*}"
    case "${_hearth_key}" in
      PATH|PYTHONPATH|PYTHONHOME|PYTHONEXECUTABLE|HOME|DYLD_LIBRARY_PATH|DYLD_FRAMEWORK_PATH|DYLD_INSERT_LIBRARIES|DYLD_FALLBACK_LIBRARY_PATH|LD_LIBRARY_PATH|LD_PRELOAD|HEARTH_NB_CUTOVER|HEARTH_NB_TEST_DAEMON)
        continue
        ;;
      *[!A-Za-z0-9_]*|[0-9]*)
        continue
        ;;
    esac
    export "${_hearth_line}"
  done < <(/bin/bash -c '
    set -euo pipefail
    set -a
    # shellcheck disable=SC1090
    source "$1"
    set +a
    unset HEARTH_NB_CUTOVER
    unset HEARTH_NB_TEST_DAEMON
    unset PATH PYTHONPATH PYTHONHOME PYTHONEXECUTABLE HOME
    unset DYLD_LIBRARY_PATH DYLD_FRAMEWORK_PATH DYLD_INSERT_LIBRARIES
    unset DYLD_FALLBACK_LIBRARY_PATH LD_LIBRARY_PATH LD_PRELOAD
    printf "%s\n" "HEARTH_DOTENV_IMPORT_OK=1"
    /usr/bin/env
  ' _ "${SUP}/.env")
  [[ "${_hearth_saw_ok}" -eq 1 ]] || exit 1
fi
unset HEARTH_NB_CUTOVER
unset HEARTH_NB_TEST_DAEMON
export HEARTH_DATA_DIR="${HOME}/Library/Application Support/Hearth/data/nb"
mkdir -p "${SUP}/data/nb"
exec "${SUP}/venv-nb/bin/python" -m hearth_nb telegram
EOF
  chmod 755 "${WRAPPER}"
fi

python3 - "${TEMPLATE}" "${PLIST}" "${WRAPPER}" "${SUP}" "${LOGS}" "${DATA_DIR}" <<'PY'
import pathlib, sys
template, dest, wrapper, support, logs, data_dir = sys.argv[1:]
text = pathlib.Path(template).read_text(encoding="utf-8")
text = (
    text.replace("__HEARTH_LAUNCH_WRAPPER__", wrapper)
    .replace("__HEARTH_APP_SUPPORT__", support)
    .replace("__HEARTH_LOGS_DIR__", logs)
    .replace("__HEARTH_DATA_DIR__", data_dir)
)
pathlib.Path(dest).write_text(text, encoding="utf-8")
PY

DOMAIN="gui/$(id -u)"
launchctl bootout "${DOMAIN}/${LEGACY_LABEL}" 2>/dev/null || true
launchctl disable "${DOMAIN}/${LEGACY_LABEL}" 2>/dev/null || true
rm -f "${HOME}/Library/LaunchAgents/${LEGACY_LABEL}.plist"

if [[ "${LOAD}" == "1" ]]; then
  launchctl bootout "${DOMAIN}/${LABEL}" 2>/dev/null || true
  launchctl enable "${DOMAIN}/${LABEL}" 2>/dev/null || true
  launchctl bootstrap "${DOMAIN}" "${PLIST}"
fi
echo "com.hearth.nb synced (${NB_PY})"
