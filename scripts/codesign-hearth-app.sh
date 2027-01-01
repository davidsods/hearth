#!/usr/bin/env bash
# Ad hoc or Developer ID signing for Hearth.app after all Resources are staged.
# Signs nested Mach-O binaries and bundles inside-out, then the outer .app.

# The signer and installer must resolve the same executable, including Python's
# relative symlink, without following a link out of the app.
hearth_test_engine_executable() {
  local app="$1" arch="$2" executable description
  executable="$(python3 - "${app}" "${arch}" <<'PY'
import os
from pathlib import Path
import sys

try:
    bundle = Path(sys.argv[1]).resolve(strict=True)
    exe = (bundle / f"Contents/Resources/hearth-nb/python-{sys.argv[2]}/bin/python3").resolve(strict=True)
    exe.relative_to(bundle)
except (OSError, RuntimeError, ValueError):
    sys.exit(1)
if not exe.is_file() or not os.access(exe, os.X_OK):
    sys.exit(1)
print(exe)
PY
  )" || return 1
  description="$(file -b "${executable}")" || return 1
  case "${description}" in
    "Mach-O 64-bit executable ${arch}"|"Mach-O 64-bit executable ${arch} "*) ;;
    *) return 1 ;;
  esac
  printf '%s\n' "${executable}"
}

# The installer sources the resolver without running the signing pass.
[[ "${BASH_SOURCE[0]}" == "$0" ]] || return 0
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
engine_entitlements=""
trap 'rm -f "${mach_o_list}" "${host_entitlements}" "${engine_entitlements}"' EXIT

while IFS= read -r -d '' f; do
  if [[ "$(file -b "${f}")" == *Mach-O* ]]; then
    printf '%s\n' "${f}"
  fi
done < <(find "${APP_PATH}" -type f -print0) | awk '{ print gsub(/\//, "/", $0), $0 }' | sort -k1 -nr -k2 | cut -d' ' -f2- > "${mach_o_list}"

while IFS= read -r f; do
  [[ -z "${f}" ]] && continue
  log "${f}"
  csign_file "${f}"
done < "${mach_o_list}"

if [[ "${HEARTH_CODE_SIGN_TEST_ENGINE:-}" == 1 ]]; then
  engine_entitlements="$(mktemp)"
  cat > "${engine_entitlements}" <<'ENT'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>com.apple.security.app-sandbox</key>
  <true/>
  <key>com.apple.security.inherit</key>
  <true/>
</dict>
</plist>
ENT
  for arch in arm64 x86_64; do
    executable="$(hearth_test_engine_executable "${APP_PATH}" "${arch}")" || {
      echo "error: hearth-nb Python for ${arch} is missing, outside the bundle or not an executable of that architecture" >&2
      exit 1
    }
    log "signing sandboxed hearth-nb Python for ${arch}"
    csign_bundle "${executable}" "${engine_entitlements}"
  done
fi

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
