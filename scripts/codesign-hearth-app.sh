#!/usr/bin/env bash
# Ad hoc or Developer ID signing for Hearth.app after all Resources are staged.
# Signs nested Mach-O binaries and bundles inside-out, then the outer .app.
set -euo pipefail

APP_PATH="${1:?Usage: codesign-hearth-app.sh /path/to/Hearth.app}"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "error: codesign-hearth-app.sh requires macOS" >&2
  exit 1
fi

if [[ ! -d "${APP_PATH}" ]]; then
  echo "error: not a directory: ${APP_PATH}" >&2
  exit 1
fi

IDENTITY="${HEARTH_CODE_SIGN_IDENTITY:--}"
ENTITLEMENTS="${HEARTH_CODE_SIGN_ENTITLEMENTS:-}"

log() { printf '==> codesign: %s\n' "$*"; }

csign_file() {
  local target="$1"
  local -a args=(--force --sign "${IDENTITY}" --timestamp=none)
  if [[ "${IDENTITY}" != "-" ]]; then
    args+=(--options runtime)
  fi
  codesign "${args[@]}" "${target}"
}

csign_bundle() {
  local target="$1"
  local entitlements_file="${2:-}"
  local -a args=(--force --sign "${IDENTITY}" --timestamp=none)
  if [[ "${IDENTITY}" != "-" ]]; then
    args+=(--options runtime)
  fi
  if [[ -n "${entitlements_file}" && -f "${entitlements_file}" ]]; then
    args+=(--entitlements "${entitlements_file}")
  fi
  codesign "${args[@]}" "${target}"
}

log "identity=${IDENTITY}"

mach_o_list="$(mktemp)"
trap 'rm -f "${mach_o_list}"' EXIT

while IFS= read -r -d '' f; do
  if file -b "${f}" | grep -q 'Mach-O'; then
    printf '%s\n' "${f}"
  fi
done < <(find "${APP_PATH}" -type f -print0) | awk '{ print gsub(/\//, "/", $0), $0 }' | sort -k1 -nr -k2 | cut -d' ' -f2- > "${mach_o_list}"

while IFS= read -r f; do
  [[ -z "${f}" ]] && continue
  log "${f}"
  csign_file "${f}"
done < "${mach_o_list}"

while IFS= read -r -d '' fw; do
  log "${fw}"
  csign_bundle "${fw}"
done < <(find "${APP_PATH}" -depth -type d -name '*.framework' -print0)

while IFS= read -r -d '' nested; do
  log "${nested}"
  csign_bundle "${nested}"
done < <(find "${APP_PATH}/Contents" -depth -type d -name '*.app' -print0 2>/dev/null || true)

log "app bundle ${APP_PATH}"
csign_bundle "${APP_PATH}" "${ENTITLEMENTS}"

log "done"