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
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOST="${APP_PATH}/Contents/Helpers/HearthNBHost.app"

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
  [[ "${target}" != "${HOST}" ]] || args+=(--identifier com.hearth.app.nb-host)
  if [[ -n "${entitlements_file}" && -f "${entitlements_file}" ]]; then
    args+=(--entitlements "${entitlements_file}")
  fi
  codesign "${args[@]}" "${target}"
}

log "identity=${IDENTITY}"

mach_o_list="$(mktemp)"
host_entitlements="$(mktemp)"
trap 'rm -f "${mach_o_list}" "${host_entitlements}"' EXIT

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
  if [[ "${nested}" != "${HOST}" || "${IDENTITY}" == "-" ]]; then
    [[ "${nested}" != "${HOST}" ]] || rm -f "${HOST}/Contents/embedded.provisionprofile"
    csign_bundle "${nested}"
    continue
  fi
  team="$(codesign -dv "${HOST}/Contents/MacOS/HearthNBHost" 2>&1 | sed -n 's/^TeamIdentifier=//p')"
  [[ "${team}" =~ ^[A-Z0-9]{10}$ ]] || { echo "error: cannot determine host signing team" >&2; exit 1; }
  sed "s/\$(AppIdentifierPrefix)/${team}./g" "${SCRIPT_DIR}/hearth-nb-host.entitlements" > "${host_entitlements}"
  profile="${HEARTH_NB_HOST_PROVISIONING_PROFILE:-}"
  embedded="${HOST}/Contents/embedded.provisionprofile"
  if [[ -n "${profile}" ]]; then
    [[ -f "${profile}" && -r "${profile}" ]] || { echo "error: HEARTH_NB_HOST_PROVISIONING_PROFILE is missing or unreadable: ${profile}" >&2; exit 1; }
    [[ "${profile}" -ef "${embedded}" ]] || cp "${profile}" "${embedded}"
    /usr/libexec/PlistBuddy -c "Add :com.apple.application-identifier string ${team}.com.hearth.app.nb-host" \
      -c "Add :com.apple.developer.team-identifier string ${team}" "${host_entitlements}"
  else
    rm -f "${embedded}"
    host_entitlements=""
    log "warning: no HEARTH_NB_HOST_PROVISIONING_PROFILE; signing HearthNBHost without keychain-access-groups (data-protection Keychain unavailable)"
  fi
  csign_bundle "${nested}" "${host_entitlements}"
done < <(find "${APP_PATH}/Contents" -depth -type d -name '*.app' -print0 2>/dev/null || true)

log "app bundle ${APP_PATH}"
csign_bundle "${APP_PATH}" "${ENTITLEMENTS}"

log "done"