#!/usr/bin/env bash
# Point com.hearth.nb at venv-nb.
# com.hearth.daemon stays loaded until `python -m hearth_nb doctor` passes.
# If nb does not come up, the legacy LaunchAgent is loaded again.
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
# Existing data directory. hearth-nb stores files under $HEARTH_DATA_DIR/nb.
DATA_DIR="${SUP}/data"
LOGS="${SUP}/logs"
BIN="${SUP}/bin"
WRAPPER="${BIN}/hearth-nb-launch"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
LEGACY_PLIST="${HOME}/Library/LaunchAgents/${LEGACY_LABEL}.plist"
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

cat > "${WRAPPER}" <<'EOF'
#!/bin/bash
set -euo pipefail
SUP="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -f "${SUP}/.env" ]]; then
  # Literal KEY=value only. Do not source: a value like $(...) would run.
  _hearth_dotenv_ok=1
  _hearth_pass=0
  while [[ "${_hearth_pass}" -lt 2 ]]; do
    while IFS= read -r _hearth_line || [[ -n "${_hearth_line}" ]]; do
      _hearth_line="${_hearth_line%$'\r'}"
      _hearth_line="${_hearth_line#"${_hearth_line%%[![:space:]]*}"}"
      [[ -z "${_hearth_line}" ]] && continue
      case "${_hearth_line}" in
        "#"*) continue ;;
      esac
      if [[ "${_hearth_line}" == export[[:space:]]* ]]; then
        _hearth_line="${_hearth_line#export}"
        _hearth_line="${_hearth_line#"${_hearth_line%%[![:space:]]*}"}"
      fi
      case "${_hearth_line}" in
        *=*) ;;
        *) _hearth_dotenv_ok=0 ;;
      esac
      [[ "${_hearth_dotenv_ok}" -eq 1 ]] || break
      _hearth_key="${_hearth_line%%=*}"
      _hearth_value="${_hearth_line#*=}"
      case "${_hearth_key}" in
        [A-Za-z_][A-Za-z0-9_]*) ;;
        *) _hearth_dotenv_ok=0 ;;
      esac
      case "${_hearth_key}" in
        *[!A-Za-z0-9_]*) _hearth_dotenv_ok=0 ;;
      esac
      [[ "${_hearth_dotenv_ok}" -eq 1 ]] || break
      if printf '%s' "${_hearth_value}" | /usr/bin/grep -q '[$`\\;&|<>()]'; then
        _hearth_dotenv_ok=0
        break
      fi
      if [[ "${_hearth_pass}" -eq 1 ]]; then
        case "${_hearth_key}" in
          PATH|PYTHONPATH|PYTHONHOME|PYTHONEXECUTABLE|HOME|LD_LIBRARY_PATH|LD_PRELOAD|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|http_proxy|https_proxy|all_proxy|SSL_CERT_FILE|SSL_CERT_DIR|REQUESTS_CA_BUNDLE|BASH_ENV|PYTHONSTARTUP|HEARTH_NB_CUTOVER|HEARTH_NB_TEST_DAEMON|HEARTH_NB_PRODUCTION_TOKEN|HEARTH_LAUNCH_AGENT_LABEL|HEARTH_ALLOWED_TEST_BOT_IDS|DYLD_*|LD_*|_hearth_*|hearth_nb_*)
            continue
            ;;
          *[!A-Za-z0-9_]*|[0-9]*)
            continue
            ;;
        esac
        export "${_hearth_key}=${_hearth_value}"
      fi
    done < "${SUP}/.env"
    [[ "${_hearth_dotenv_ok}" -eq 1 ]] || break
    _hearth_pass=$((_hearth_pass + 1))
  done
  if [[ "${_hearth_dotenv_ok}" -ne 1 ]]; then
    echo "error: refusing Application Support .env because a line is not a literal KEY=value." >&2
    exit 1
  fi
fi
unset HEARTH_NB_CUTOVER
unset HEARTH_NB_TEST_DAEMON
unset HEARTH_NB_PRODUCTION_TOKEN
# Existing data directory. hearth-nb writes under $HEARTH_DATA_DIR/nb.
export HEARTH_DATA_DIR="${SUP}/data"
mkdir -p "${HEARTH_DATA_DIR}"
exec "${SUP}/venv-nb/bin/python" -m hearth_nb telegram
EOF
chmod 755 "${WRAPPER}"

# Health check before the classic daemon is stopped. Discard output; never log tokens.
if ! "${NB_PY}" -m hearth_nb doctor >/dev/null 2>&1; then
  rm -f "${PLIST}"
  echo "error: hearth-nb health check failed; leaving ${LEGACY_LABEL} in place" >&2
  exit 1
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

if [[ "${LOAD}" != "1" ]]; then
  echo "com.hearth.nb plist written; ${LEGACY_LABEL} left loaded"
  exit 0
fi

DOMAIN="gui/$(id -u)"

rollback_to_legacy() {
  echo "error: hearth-nb did not stay healthy; restoring ${LEGACY_LABEL}" >&2
  launchctl bootout "${DOMAIN}/${LABEL}" 2>/dev/null || true
  rm -f "${PLIST}"
  if [[ -f "${LEGACY_PLIST}" ]]; then
    launchctl enable "${DOMAIN}/${LEGACY_LABEL}" 2>/dev/null || true
    launchctl bootstrap "${DOMAIN}" "${LEGACY_PLIST}" 2>/dev/null || true
  fi
}

# The legacy plist stays on disk until nb is actually loaded.
launchctl bootout "${DOMAIN}/${LEGACY_LABEL}" 2>/dev/null || true
launchctl bootout "${DOMAIN}/${LABEL}" 2>/dev/null || true
launchctl enable "${DOMAIN}/${LABEL}" 2>/dev/null || true
if ! launchctl bootstrap "${DOMAIN}" "${PLIST}"; then
  rollback_to_legacy
  exit 1
fi
if ! launchctl print "${DOMAIN}/${LABEL}" >/dev/null 2>&1; then
  rollback_to_legacy
  exit 1
fi

launchctl disable "${DOMAIN}/${LEGACY_LABEL}" 2>/dev/null || true
rm -f "${LEGACY_PLIST}"
echo "com.hearth.nb synced (${NB_PY})"
