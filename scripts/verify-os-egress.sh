#!/usr/bin/env bash
# Mac verification for HEA-242 OS egress on com.hearth.nb-test (owner machine).
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "verify-os-egress.sh is macOS-only." >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
NB_TEST_DIR="${HEARTH_NB_TEST_DIR:-${HOME}/.hearth/nb-test}"
EGRESS_LOG="${NB_TEST_DIR}/logs/egress.jsonl"
LABEL="com.hearth.nb-test"
DOMAIN="gui/$(id -u)"
# Default away from the test-bot proxy (18443) so verify can run while nb-test is up.
PROXY_PORT="${HEARTH_NB_EGRESS_PROXY_PORT:-18444}"
PROXY_PID=""

resolve_nb_python() {
  if [[ -n "${HEARTH_NB_PYTHON:-}" && -x "${HEARTH_NB_PYTHON}" ]]; then
    echo "${HEARTH_NB_PYTHON}"
    return
  fi
  if [[ -x "${REPO_ROOT}/.venv-hearth-nb/bin/python" ]]; then
    echo "${REPO_ROOT}/.venv-hearth-nb/bin/python"
    return
  fi
  command -v python3
}

cleanup() {
  if [[ -n "${PROXY_PID}" ]]; then
    kill "${PROXY_PID}" 2>/dev/null || true
    wait "${PROXY_PID}" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

NB_PYTHON="$(resolve_nb_python)"
export PYTHONPATH="${REPO_ROOT}/hearth-nb/src:${REPO_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"
export HEARTH_DATA_DIR="${NB_TEST_DIR}"
export HEARTH_EGRESS_LOG="${EGRESS_LOG}"
export HEARTH_NB_OS_EGRESS_ENFORCE=1
export HEARTH_NB_EGRESS_PROXY_PORT="${PROXY_PORT}"

mkdir -p "${NB_TEST_DIR}/logs"
touch "${EGRESS_LOG}"

echo "==> launchd: ${DOMAIN}/${LABEL}"
if ! launchctl print "${DOMAIN}/${LABEL}" >/dev/null 2>&1; then
  echo "error: ${LABEL} is not loaded. Run scripts/install-nb-test-launch-agent.sh first." >&2
  exit 1
fi

program="$(
  launchctl print "${DOMAIN}/${LABEL}" 2>/dev/null | awk '
    /program = / { sub(/^.*program = /, ""); print; exit }
  '
)"
echo "    program=${program:-unknown}"

export HEARTH_NB_EGRESS_PERMIT_SOCKET="${HEARTH_NB_EGRESS_PERMIT_SOCKET:-${TMPDIR:-/tmp}/hearth-nb-egress-permit-verify.$$}"

echo "==> start localhost egress proxy on 127.0.0.1:${PROXY_PORT}"
"${NB_PYTHON}" -m hearth_nb.egress_proxy serve --port "${PROXY_PORT}" &
PROXY_PID=$!
sleep 0.3
if ! kill -0 "${PROXY_PID}" 2>/dev/null; then
  echo "error: egress proxy failed to start" >&2
  exit 1
fi

PROFILE="${NB_TEST_DIR}/os-egress.sb"
"${NB_PYTHON}" -m hearth_nb.os_egress write-profile "${PROFILE}"
echo "==> wrote profile ${PROFILE}"

if grep -q 'remote ip "\*:' "${PROFILE}"; then
  echo "error: profile must not contain wildcard remote ip rules (use localhost proxy)" >&2
  exit 1
fi

EVIL_HOST="93.184.216.34"
ALLOW_HOST="api.telegram.org"

echo "==> direct sandbox TCP to ${EVIL_HOST}:443 (expect OS refuse)"
set +e
probe_rc=0
/usr/bin/sandbox-exec -f "${PROFILE}" "${NB_PYTHON}" -m hearth_nb.os_egress probe-connect "${EVIL_HOST}" 443 || probe_rc=$?
set -e
if [[ "${probe_rc}" -eq 0 ]]; then
  echo "error: direct external :443 connect unexpectedly succeeded" >&2
  exit 1
fi
echo "    direct :443 blocked (good)"

echo "==> CONNECT via proxy to non-allowlisted host (expect proxy deny)"
before_lines="$(wc -l <"${EGRESS_LOG}" | tr -d ' ')"
set +e
proxy_status="$(
  /usr/bin/sandbox-exec -f "${PROFILE}" /usr/bin/curl -sS -o /dev/null -w '%{http_code}' -m 5 \
    --proxy "http://127.0.0.1:${PROXY_PORT}" "https://${EVIL_HOST}/" 2>/dev/null
)"
proxy_rc=$?
set -e
if [[ "${proxy_rc}" -eq 0 ]]; then
  case "${proxy_status}" in
    403 | 407) ;;
    *)
      echo "error: curl completed to blocked host via proxy (exit=0 http_code=${proxy_status})" >&2
      exit 1
      ;;
  esac
fi
if [[ "${proxy_status}" =~ ^[0-9]+$ && "${proxy_status}" != "000" && "${proxy_status}" != "403" && "${proxy_status}" != "407" ]]; then
  echo "error: received HTTP response from blocked host via proxy (http_code=${proxy_status})" >&2
  exit 1
fi
set +e
tls_rc=0
/usr/bin/sandbox-exec -f "${PROFILE}" "${NB_PYTHON}" -m hearth_nb.os_egress probe-proxy-tunnel \
  "${EVIL_HOST}" 443 --proxy-port "${PROXY_PORT}" || tls_rc=$?
set -e
if [[ "${tls_rc}" -eq 0 ]]; then
  echo "error: TCP/TLS tunnel to blocked host via proxy unexpectedly succeeded" >&2
  exit 1
fi
after_lines="$(wc -l <"${EGRESS_LOG}" | tr -d ' ')"
if [[ "${after_lines}" -le "${before_lines}" ]]; then
  echo "error: expected egress_blocked row after proxy deny in ${EGRESS_LOG}" >&2
  exit 1
fi
echo "    proxy deny logged (good)"

echo "==> CONNECT via proxy to allowlisted ${ALLOW_HOST} (expect success)"
set +e
allow_rc=0
/usr/bin/sandbox-exec -f "${PROFILE}" /usr/bin/curl -sS -m 10 -o /dev/null \
  --proxy "http://127.0.0.1:${PROXY_PORT}" "https://${ALLOW_HOST}/" || allow_rc=$?
set -e
if [[ "${allow_rc}" -ne 0 ]]; then
  echo "error: proxy could not reach allowlisted ${ALLOW_HOST} (curl exit ${allow_rc})" >&2
  exit 1
fi
echo "    allowlisted host reachable via proxy (good)"

echo "==> loopback Ollama port check"
set +e
ollama_rc=0
/usr/bin/sandbox-exec -f "${PROFILE}" /usr/bin/nc -z -w 2 127.0.0.1 11434 || ollama_rc=$?
set -e
if [[ "${ollama_rc}" -eq 0 ]]; then
  echo "    127.0.0.1:11434 reachable (Ollama or listener expected on your Mac)"
else
  echo "    note: nothing listening on 127.0.0.1:11434 — start Ollama if you expect PASS here"
fi

echo "==> summarize egress log"
"${NB_PYTHON}" -m hearth_nb.egress summarize "${EGRESS_LOG}"

echo "verify-os-egress: OK"