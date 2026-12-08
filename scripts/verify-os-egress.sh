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

NB_PYTHON="$(resolve_nb_python)"
export PYTHONPATH="${REPO_ROOT}/hearth-nb/src:${REPO_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"
export HEARTH_DATA_DIR="${NB_TEST_DIR}"
export HEARTH_EGRESS_LOG="${EGRESS_LOG}"
export HEARTH_NB_OS_EGRESS_ENFORCE=1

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

PROFILE="${NB_TEST_DIR}/os-egress.sb"
"${NB_PYTHON}" -m hearth_nb.os_egress write-profile "${PROFILE}"
echo "==> wrote profile ${PROFILE}"

EVIL_IP="93.184.216.34"
BLOCKED_PORT="80"
echo "==> probe blocked remote port ${EVIL_IP}:${BLOCKED_PORT} (expect OS deny)"
if /usr/bin/sandbox-exec -f "${PROFILE}" "${NB_PYTHON}" -m hearth_nb.os_egress probe-connect "${EVIL_IP}" "${BLOCKED_PORT}"; then
  echo "error: probe unexpectedly connected on a non-allowed port" >&2
  exit 1
fi
echo "    connect refused at OS layer (good)"

echo "==> subprocess curl HTTP on blocked port (OS deny)"
if /usr/bin/sandbox-exec -f "${PROFILE}" /usr/bin/curl -sS -m 2 "http://${EVIL_IP}/" >/dev/null 2>&1; then
  echo "error: curl reached remote host on port 80" >&2
  exit 1
fi
echo "    curl blocked (good)"

DENIED_HOST="api.openai.com"
DENIED_PORT="443"
echo "==> probe non-allowlisted host ${DENIED_HOST}:${DENIED_PORT} (expect in-process egress_blocked)"
export HEARTH_NB_EGRESS_ENFORCE_ENABLED=1
before_lines="$(wc -l <"${EGRESS_LOG}" | tr -d ' ')"
PROBE_ENFORCE="$(
  cat <<'PY'
import socket
from hearth_nb.egress import maybe_install_egress_hooks

maybe_install_egress_hooks()
try:
    socket.create_connection(("api.openai.com", 443), timeout=2)
except OSError:
    pass
PY
)"
if /usr/bin/sandbox-exec -f "${PROFILE}" "${NB_PYTHON}" -c "${PROBE_ENFORCE}"; then
  echo "error: in-process guard allowed a blocked host on 443" >&2
  exit 1
fi
after_lines="$(wc -l <"${EGRESS_LOG}" | tr -d ' ')"
if [[ "${after_lines}" -le "${before_lines}" ]]; then
  echo "error: expected egress_blocked row in ${EGRESS_LOG}" >&2
  exit 1
fi
if ! "${NB_PYTHON}" -c "
import json
from pathlib import Path
found = False
for line in Path('${EGRESS_LOG}').read_text(encoding='utf-8').splitlines():
    row = json.loads(line)
    if row.get('kind') != 'egress_blocked':
        continue
    if row.get('host') == '${DENIED_HOST}' and row.get('layer') == 'enforce':
        found = True
        break
raise SystemExit(0 if found else 1)
"; then
  echo "error: expected egress_blocked with layer=enforce for ${DENIED_HOST}" >&2
  exit 1
fi
echo "    in-process guard logged egress_blocked (good)"

echo "==> loopback Ollama port check"
if /usr/bin/sandbox-exec -f "${PROFILE}" /usr/bin/nc -z -w 2 127.0.0.1 11434; then
  echo "    127.0.0.1:11434 reachable (Ollama or listener expected on your Mac)"
else
  echo "    note: nothing listening on 127.0.0.1:11434 — start Ollama if you expect PASS here"
fi

echo "==> summarize egress log"
"${NB_PYTHON}" -m hearth_nb.egress summarize "${EGRESS_LOG}"

echo "verify-os-egress: OK"