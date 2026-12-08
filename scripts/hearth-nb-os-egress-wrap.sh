#!/usr/bin/env bash
# Wrap hearth-nb under sandbox-exec when HEARTH_NB_OS_EGRESS_ENFORCE is on (HEA-242).
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "usage: hearth-nb-os-egress-wrap.sh <command> [args...]" >&2
  exit 2
fi

_enforce="${HEARTH_NB_OS_EGRESS_ENFORCE:-}"
case "${_enforce,,}" in
  1 | true | yes | on) ;;
  *)
    exec "$@"
    ;;
esac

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
"${PY}" -m hearth_nb.os_egress write-profile "${PROFILE}"

if [[ ! -x /usr/bin/sandbox-exec ]]; then
  echo "sandbox-exec not found; refusing to start without OS egress enforcement." >&2
  exit 1
fi

exec /usr/bin/sandbox-exec -f "${PROFILE}" "$@"