#!/usr/bin/env bash
# Point com.hearth.nb at the selected bundled release or repo venv.
# com.hearth.daemon stays loaded until hearth-nb has a stable live PID.
# If nb does not come up, the legacy LaunchAgent is loaded again.
# The app rewrites the launch wrapper if this copy drifts; the safety lines match DaemonManager.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "error: hearth-nb LaunchAgent sync requires macOS" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/hearth-nb-cutover-env.sh
source "${SCRIPT_DIR}/lib/hearth-nb-cutover-env.sh"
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
LEGACY_BACKUP="${SUP}/.hearth-legacy-launch-agent.plist.backup"
TEMPLATE="${SCRIPT_DIR}/com.hearth.nb.plist.template"
LOAD="${HEARTH_SYNC_LAUNCH_AGENT_LOAD:-1}"
DOMAIN="gui/$(id -u)"
STABLE_PID_SECONDS="${HEARTH_NB_STABLE_PID_SECONDS:-6}"
BOOTOUT_GONE_TIMEOUT="${HEARTH_BOOTOUT_GONE_TIMEOUT:-10}"
APP="${HEARTH_APP_PATH:-/Applications/Hearth.app}"
RELEASE_ID=""
RUNTIME_DIR=""
PROTECTED=0
if [[ -n "${HEARTH_APP_PATH:-}" || -d "${APP}/Contents/Helpers" ]]; then
  APP="$(cd "${APP}" && pwd -P)"
  NB_PY="${APP}/Contents/Helpers/HearthNBHost.app/Contents/MacOS/HearthNBHost"
  [[ -x "${NB_PY}" ]] || { echo "error: signed daemon host missing at ${NB_PY}" >&2; exit 1; }
  NB="${APP}/Contents/Resources/hearth-nb"
  RUNTIME_DIR="$(bash "${NB}/scripts/hearth-nb-bootstrap-bundled.sh" "${NB}" "${SUP}" "${APP}/Contents/Info.plist")"
  RELEASE_ID="${RUNTIME_DIR##*/}"
  if [[ -f "${SUP}/install-receipt.json" ]] && python3 -c '
import json, sys
with open(sys.argv[1]) as receipt:
    sys.exit(json.load(receipt).get("protected_runtime") is not True)
' "${SUP}/install-receipt.json"; then
    PROTECTED=1
    RUNTIME_DIR="/Library/Application Support/Hearth/releases/${RELEASE_ID}"
  fi
  HEARTH_RELEASE_ID="${RELEASE_ID}" "${NB_PY}" "${RUNTIME_DIR}" --check
fi

if [[ ! -x "${NB_PY}" ]]; then
  echo "error: venv-nb python missing at ${NB_PY}" >&2
  exit 1
fi
if [[ ! -f "${TEMPLATE}" ]]; then
  echo "error: missing ${TEMPLATE}" >&2
  exit 1
fi

mkdir -p "${BIN}" "${DATA_DIR}" "${LOGS}" "${HOME}/Library/LaunchAgents"

log() { printf '==> %s\n' "$*"; }

launchctl_print_field() {
  local service="$1"
  local field="$2"
  local line trimmed
  line="$(launchctl print "${service}" 2>/dev/null | awk -v want="${field}" '
    {
      gsub(/^[ \t]+/, "", $0)
      if (index($0, want " = ") == 1) {
        sub(want " = ", "")
        print $0
        exit
      }
    }
  ')" || true
  printf '%s' "${line}"
}

job_registered() {
  launchctl print "${DOMAIN}/$1" >/dev/null 2>&1
}

wait_for_job_gone() {
  local label="$1"
  local deadline=$((SECONDS + BOOTOUT_GONE_TIMEOUT))
  while (( SECONDS < deadline )); do
    if ! job_registered "${label}"; then
      return 0
    fi
    sleep 0.2
  done
  job_registered "${label}" && return 1
  return 0
}

# Boot nb (or another job) out and confirm launchd dropped it before loading legacy.
ensure_job_gone() {
  local label="$1"
  local attempt
  for attempt in 1 2 3; do
    launchctl bootout "${DOMAIN}/${label}" 2>/dev/null || true
    if wait_for_job_gone "${label}"; then
      return 0
    fi
  done
  if job_registered "${label}"; then
    echo "error: ${label} is still registered after bootout; refusing to load ${LEGACY_LABEL} (would run two engines)" >&2
    return 1
  fi
  return 0
}

bootstrap_launch_agent_with_retry() {
  local plist="$1"
  local attempt backoff msg
  local backoffs=(1 2)
  local errfile
  errfile="$(mktemp)"
  for attempt in 1 2 3; do
    if launchctl bootstrap "${DOMAIN}" "${plist}" 2>"${errfile}"; then
      rm -f "${errfile}"
      return 0
    fi
    msg="$(cat "${errfile}")"
    if [[ "${msg}" != *"Bootstrap failed: 5"* && "${msg}" != *"Input/output error"* ]]; then
      rm -f "${errfile}"
      printf '%s\n' "${msg}" >&2
      return 1
    fi
    backoff="${backoffs[$((attempt - 1))]:-2}"
    sleep "${backoff}"
  done
  rm -f "${errfile}"
  printf '%s\n' "${msg}" >&2
  return 1
}

wait_for_stable_live_pid() {
  local label="$1"
  local service="${DOMAIN}/${label}"
  local pid1 runs1 pid2 runs2
  pid1="$(launchctl_print_field "${service}" pid)"
  runs1="$(launchctl_print_field "${service}" runs)"
  if ! [[ "${pid1}" =~ ^[0-9]+$ ]] || [[ "${pid1}" -le 0 ]]; then
    return 1
  fi
  if ! kill -0 "${pid1}" 2>/dev/null; then
    return 1
  fi
  sleep "${STABLE_PID_SECONDS}"
  pid2="$(launchctl_print_field "${service}" pid)"
  runs2="$(launchctl_print_field "${service}" runs)"
  [[ "${pid1}" == "${pid2}" ]] || return 1
  [[ "${runs1}" == "${runs2}" ]] || return 1
  kill -0 "${pid2}" 2>/dev/null
}

launch_agent_has_live_pid() {
  local label="$1"
  local pid
  pid="$(launchctl_print_field "${DOMAIN}/${label}" pid)"
  [[ "${pid}" =~ ^[0-9]+$ ]] && [[ "${pid}" -gt 0 ]] && kill -0 "${pid}" 2>/dev/null
}

restore_legacy_agent() {
  if [[ ! -f "${LEGACY_PLIST}" && -f "${LEGACY_BACKUP}" ]]; then
    cp -p "${LEGACY_BACKUP}" "${LEGACY_PLIST}"
  fi
  if [[ ! -f "${LEGACY_PLIST}" ]]; then
    echo "error: cannot restore ${LEGACY_LABEL}; plist backup missing" >&2
    return 1
  fi
  if job_registered "${LEGACY_LABEL}" && launch_agent_has_live_pid "${LEGACY_LABEL}"; then
    return 0
  fi
  if job_registered "${LEGACY_LABEL}"; then
    ensure_job_gone "${LEGACY_LABEL}" || return 1
  fi
  launchctl enable "${DOMAIN}/${LEGACY_LABEL}" 2>/dev/null || true
  if ! bootstrap_launch_agent_with_retry "${LEGACY_PLIST}"; then
    if job_registered "${LEGACY_LABEL}" && launch_agent_has_live_pid "${LEGACY_LABEL}"; then
      return 0
    fi
    echo "error: failed to bootstrap ${LEGACY_LABEL} during rollback" >&2
    return 1
  fi
  if ! wait_for_stable_live_pid "${LEGACY_LABEL}"; then
    echo "error: ${LEGACY_LABEL} restored but has no stable live PID" >&2
    return 1
  fi
  return 0
}

ensure_legacy_agent_running() {
  if job_registered "${LEGACY_LABEL}" && launch_agent_has_live_pid "${LEGACY_LABEL}"; then
    return 0
  fi
  if job_registered "${LEGACY_LABEL}"; then
    launchctl kickstart -k "${DOMAIN}/${LEGACY_LABEL}" 2>/dev/null || true
    sleep 0.5
    if launch_agent_has_live_pid "${LEGACY_LABEL}"; then
      return 0
    fi
  fi
  restore_legacy_agent
}

rollback_to_legacy() {
  echo "error: hearth-nb did not stay healthy; restoring ${LEGACY_LABEL}" >&2
  ensure_job_gone "${LABEL}" || return 1
  launchctl disable "${DOMAIN}/${LABEL}" 2>/dev/null || true
  rm -f "${PLIST}"
  restore_legacy_agent
}

wrapper_tmp="$(mktemp "${WRAPPER}.XXXXXX")"
trap 'rm -f "${wrapper_tmp}"' EXIT
cat > "${wrapper_tmp}" <<'EOF'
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
          PATH|PYTHONPATH|PYTHONHOME|PYTHONEXECUTABLE|__PYVENV_LAUNCHER__|HOME|LD_LIBRARY_PATH|LD_PRELOAD|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|http_proxy|https_proxy|all_proxy|SSL_CERT_FILE|SSL_CERT_DIR|REQUESTS_CA_BUNDLE|BASH_ENV|PYTHONSTARTUP|HEARTH_NB_CUTOVER|HEARTH_NB_TEST_DAEMON|HEARTH_NB_MAIL_FIXTURE|HEARTH_NB_RESEARCH_FIXTURE|HEARTH_NB_PRODUCTION_TOKEN|HEARTH_LAUNCH_AGENT_LABEL|HEARTH_ALLOWED_TEST_BOT_IDS|HEARTH_RELEASE_ID|HEARTH_RUNTIME_DIR|DYLD_*|LD_*|_hearth_*|hearth_nb_*)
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
unset HEARTH_NB_MAIL_FIXTURE
unset HEARTH_NB_RESEARCH_FIXTURE
unset HEARTH_NB_PRODUCTION_TOKEN __PYVENV_LAUNCHER__
# Existing data directory. hearth-nb writes under $HEARTH_DATA_DIR/nb.
export HEARTH_DATA_DIR="${SUP}/data"
mkdir -p "${HEARTH_DATA_DIR}"
EOF
if [[ -n "${RELEASE_ID}" ]]; then
  if [[ "${PROTECTED}" == "1" ]]; then
    printf '%s\n' 'export HEARTH_NB_KEYCHAIN_DATA_PROTECTION=1' >> "${wrapper_tmp}"
  fi
  printf 'export HEARTH_RELEASE_ID="${HEARTH_RELEASE_ID-%s}"\nexec %q %q\n' \
    "${RELEASE_ID}" "${NB_PY}" "${RUNTIME_DIR}" >> "${wrapper_tmp}"
else
  printf '%s\n' 'exec "${SUP}/venv-nb/bin/python" -m hearth_nb telegram' >> "${wrapper_tmp}"
fi
chmod 755 "${wrapper_tmp}"
mv -f "${wrapper_tmp}" "${WRAPPER}"

if [[ -f "${LEGACY_PLIST}" ]]; then
  cp -p "${LEGACY_PLIST}" "${LEGACY_BACKUP}"
fi

run_nb_doctor() {
  (
    set -euo pipefail
    hearth_nb_environment_for_nb_status "${SUP}"
    if [[ "${PROTECTED}" == "1" ]]; then export HEARTH_NB_KEYCHAIN_DATA_PROTECTION=1; fi
    if [[ -n "${RELEASE_ID}" ]]; then
      HEARTH_RELEASE_ID="${RELEASE_ID}" exec "${NB_PY}" "${RUNTIME_DIR}" doctor
    fi
    unset __PYVENV_LAUNCHER__
    exec "${NB_PY}" -m hearth_nb doctor
  )
}

if ! run_nb_doctor >/dev/null 2>&1; then
  echo "error: hearth-nb health check failed; leaving ${LEGACY_LABEL} in place" >&2
  if [[ "${LOAD}" == "1" ]]; then
    if job_registered "${LABEL}"; then
      if ! ensure_job_gone "${LABEL}"; then
        echo "error: ${LABEL} is still registered after bootout; refusing to change ${LEGACY_LABEL} (would run two engines)" >&2
        exit 1
      fi
      launchctl disable "${DOMAIN}/${LABEL}" 2>/dev/null || true
    fi
    rm -f "${PLIST}"
    ensure_legacy_agent_running || exit 1
  fi
  exit 1
fi

python3 - "${TEMPLATE}" "${PLIST}" "${WRAPPER}" "${SUP}" "${LOGS}" "${DATA_DIR}" "${RELEASE_ID}" "${RUNTIME_DIR}" <<'PY'
import pathlib
import sys
import xml.sax.saxutils as xs

template, dest, wrapper, support, logs, data_dir, release, runtime = sys.argv[1:]

def esc(value: str) -> str:
    return xs.escape(value, {"'": "&apos;", '"': "&quot;"})

text = pathlib.Path(template).read_text(encoding="utf-8")
text = (
    text.replace("__HEARTH_LAUNCH_WRAPPER__", esc(wrapper))
    .replace("__HEARTH_APP_SUPPORT__", esc(support))
    .replace("__HEARTH_LOGS_DIR__", esc(logs))
    .replace("__HEARTH_DATA_DIR__", esc(data_dir))
    .replace("__HEARTH_RELEASE_ID__", esc(release))
    .replace("__HEARTH_RUNTIME_DIR__", esc(runtime))
)
pathlib.Path(dest).write_text(text, encoding="utf-8")
PY

if [[ "${LOAD}" != "1" ]]; then
  echo "com.hearth.nb plist written; ${LEGACY_LABEL} left loaded"
  exit 0
fi

if job_registered "${LABEL}"; then
  ensure_job_gone "${LABEL}" || exit 1
fi
launchctl enable "${DOMAIN}/${LABEL}" 2>/dev/null || true
if ! bootstrap_launch_agent_with_retry "${PLIST}"; then
  rollback_to_legacy || exit 1
  exit 1
fi
if ! ensure_job_gone "${LEGACY_LABEL}"; then
  rollback_to_legacy || exit 1
  exit 1
fi
launchctl disable "${DOMAIN}/${LEGACY_LABEL}" 2>/dev/null || true
if ! wait_for_stable_live_pid "${LABEL}"; then
  rollback_to_legacy || exit 1
  exit 1
fi

rm -f "${LEGACY_PLIST}"
echo "com.hearth.nb synced (${NB_PY})"
