#!/usr/bin/env bash
# Wrap hearth-nb under sandbox-exec when HEARTH_NB_OS_EGRESS_ENFORCE is on (HEA-242).
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "usage: hearth-nb-os-egress-wrap.sh <command> [args...]" >&2
  exit 2
fi

_strip_foreign_proxy_env() {
  # Drop operator-supplied proxies; hearth sets its own localhost CONNECT proxy below.
  local var
  for var in \
    HTTP_PROXY HTTPS_PROXY ALL_PROXY \
    http_proxy https_proxy all_proxy; do
    unset -v "${var}" 2>/dev/null || true
  done
}

_enforce="${HEARTH_NB_OS_EGRESS_ENFORCE:-}"
_enforce_lower="$(printf '%s' "${_enforce}" | tr '[:upper:]' '[:lower:]')"
case "${_enforce_lower}" in
  1 | true | yes | on) ;;
  *)
    if [[ -n "${HEARTH_DATA_DIR:-}" ]]; then
      rm -f "${HEARTH_DATA_DIR}/os-egress.sb" 2>/dev/null || true
    fi
    exec "$@"
    ;;
esac

_strip_foreign_proxy_env

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "HEARTH_NB_OS_EGRESS_ENFORCE is set but OS egress sandbox requires macOS." >&2
  exit 1
fi

if [[ -z "${HEARTH_DATA_DIR:-}" ]]; then
  echo "HEARTH_DATA_DIR is required when HEARTH_NB_OS_EGRESS_ENFORCE is on." >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
NB_SRC="${REPO_ROOT}/hearth-nb/src"
LEGACY_SRC="${REPO_ROOT}/src"
PROFILE="${HEARTH_DATA_DIR}/os-egress.sb"
PROXY_PORT="${HEARTH_NB_EGRESS_PROXY_PORT:-18443}"
PROXY_PID=""
PERMIT_SOCK="${HEARTH_NB_EGRESS_PERMIT_SOCKET:-${TMPDIR:-/tmp}/hearth-nb-egress-permit.$$}"

_resolve_python() {
  if [[ -n "${HEARTH_NB_OS_EGRESS_PYTHON:-}" && -x "${HEARTH_NB_OS_EGRESS_PYTHON}" ]]; then
    echo "${HEARTH_NB_OS_EGRESS_PYTHON}"
    return
  fi
  if [[ -x "${REPO_ROOT}/.venv-hearth-nb/bin/python" ]]; then
    echo "${REPO_ROOT}/.venv-hearth-nb/bin/python"
    return
  fi
  if [[ $# -ge 1 && -x "$1" ]]; then
    echo "$1"
    return
  fi
  command -v python3
}

PY="$(_resolve_python "$1")"
export PYTHONPATH="${NB_SRC}:${LEGACY_SRC}${PYTHONPATH:+:${PYTHONPATH}}"
export HEARTH_NB_EGRESS_PROXY_PORT="${PROXY_PORT}"
export HEARTH_NB_EGRESS_PERMIT_SOCKET="${PERMIT_SOCK}"

_stop_proxy() {
  if [[ -n "${PROXY_PID}" ]]; then
    kill "${PROXY_PID}" 2>/dev/null || true
    wait "${PROXY_PID}" 2>/dev/null || true
    PROXY_PID=""
  fi
}

trap _stop_proxy EXIT INT TERM

"${PY}" -m hearth_nb.egress_proxy serve --port "${PROXY_PORT}" &
PROXY_PID=$!
sleep 0.2
if ! kill -0 "${PROXY_PID}" 2>/dev/null; then
  echo "egress proxy failed to start; refusing to start." >&2
  exit 1
fi

if ! "${PY}" -m hearth_nb.os_egress write-profile "${PROFILE}"; then
  echo "OS egress profile generation failed; refusing to start." >&2
  exit 1
fi

if [[ ! -x /usr/bin/sandbox-exec ]]; then
  echo "sandbox-exec not found; refusing to start without OS egress enforcement." >&2
  exit 1
fi

export HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE=1
unset HEARTH_NB_EGRESS_PROXY_TOKEN 2>/dev/null || true
export HTTP_PROXY="http://127.0.0.1:${PROXY_PORT}"
export HTTPS_PROXY="http://127.0.0.1:${PROXY_PORT}"
export NO_PROXY="127.0.0.1,localhost,[::1]"
export no_proxy="${NO_PROXY}"

# Inherited permit IPC fd (SBPL denies the socket path for new connections).
"${PY}" -c "from hearth_nb.egress_proxy_client import dup_permit_socket_to_fd; dup_permit_socket_to_fd(3)"
export HEARTH_NB_EGRESS_PERMIT_FD=3

PEER_PID_FILE="${HEARTH_DATA_DIR}/os-egress-permit-peer.pid"
rm -f "${PEER_PID_FILE}"

/usr/bin/sandbox-exec -f "${PROFILE}" "$@" &
DAEMON_PID=$!
printf '%s\n' "${DAEMON_PID}" >"${PEER_PID_FILE}"
wait "${DAEMON_PID}"
exit $?