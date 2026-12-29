#!/usr/bin/env bash
# Install origin/main as "~/Applications/Hearth Test.app" (HEA-687). See docs/test-on-your-mac.md.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${HEARTH_REPO:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
BUNDLE_ID="com.hearth.app.sidebyside-test"
DEFAULT_MODEL="qwen4:35b-a3b"
MODEL="${HEARTH_TEST_MODEL:-}"
APP_NAME="Hearth Test.app"
DEST_DIR="${HOME}/Applications"
DEST="${DEST_DIR}/${APP_NAME}"
LIVE_APP="${HEARTH_LIVE_APP:-/Applications/Hearth.app}"
LIVE_SUPPORT="${HOME}/Library/Application Support/Hearth"
AGENTS="${HOME}/Library/LaunchAgents"
PLISTBUDDY="${PLISTBUDDY:-/usr/libexec/PlistBuddy}"
LAUNCH=false
MARKER="hearth-side-by-side-isolated-launcher-v1"  # must match SideBySideTest.launcherMarker in HearthApp.swift

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
log() { printf '==> %s\n' "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model) MODEL="${2:?--model needs a name}"; shift 2 ;;
    --launch) LAUNCH=true; shift ;;
    *) die "unknown argument: $1 (usage: $0 [--model NAME] [--launch])" ;;
  esac
done

[[ "$(uname -s)" == "Darwin" ]] || die "needs macOS"
[[ "$(uname -m)" == "arm64" ]] || die "needs an Apple silicon Mac"
[[ "$(id -u)" != "0" ]] || die "do not run as root"
[[ -n "${HOME}" && "${HOME}" == /* ]] || die "HOME must be an absolute path"
if [[ -z "${MODEL}" ]]; then
  mem_gb=$(( $(sysctl -n hw.memsize) / 1073741824 ))
  (( mem_gb >= 48 )) || die "default model ${DEFAULT_MODEL} needs a 48 GB+ Mac (this one has ${mem_gb} GB); pass --model"
  MODEL="${DEFAULT_MODEL}"
fi
[[ "${MODEL}" =~ ^[A-Za-z0-9._:/-]+$ ]] || die "invalid model name"
bundle_id_of() { "${PLISTBUDDY}" -c "Print :CFBundleIdentifier" "$1/Contents/Info.plist" 2>/dev/null || true; }
check_destination() {
  [[ "${DEST}" != "${LIVE_APP}" && "${DEST_DIR}" != "/Applications" ]] || die "refusing to use /Applications"
  [[ ! -L "${DEST_DIR}" && ! -L "${DEST}" ]] || die "${DEST} and ${DEST_DIR} must not be symbolic links"
  if [[ -e "${DEST}" ]]; then
    [[ "$(bundle_id_of "${DEST}")" == "${BUNDLE_ID}" ]] || die "${DEST} exists but is not the Hearth test copy; not replacing it"
  fi
}
check_destination

app_running() { pgrep -f "${DEST}/Contents/MacOS/" >/dev/null; }
require_stopped() {
  local rc=0
  app_running || rc=$?
  case "${rc}" in
    0) die "${APP_NAME} is running; quit it first to replace it" ;;
    1) return 0 ;;
    *) die "cannot check whether ${APP_NAME} is running" ;;
  esac
}

digest() { shasum -a 256 | cut -d' ' -f1; }
# Hash every file's contents (logs and data included), link targets, names and modes. Output is one digest.
tree_digest() {
  { find "$1" -type f -exec shasum -a 256 {} + &&
    find "$1" -type l -exec sh -c 'for l; do target=$(readlink "$l") || exit 1; printf "%s -> %s\n" "$l" "$target"; done' sh {} + &&
    find "$1" -exec stat -f '%N %Sp' {} +; } | LC_ALL=C sort | digest
}
data_digest() {
  local root
  # Resolve afresh. If the root is missing, verify its nearest existing ancestor too.
  root="$(python3 - "${LIVE_SUPPORT}" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
for entry in (path, *path.parents):
    try:
        entry.lstat()
    except FileNotFoundError:
        continue
    resolved = entry.resolve(strict=True)
    if entry == path:
        print(f"{resolved}/.")
    break
PY
)" || return 1
  if [[ -z "${root}" ]]; then
    echo absent
  else
    root="${root%/.}"
    [[ -d "${root}" && ! -L "${root}" ]] && tree_digest "${root}"
  fi
}
registration_of() {
  # launchctl exits 113 for "no such job"; any other failure is a read error and fails the snapshot.
  local out rc=0
  out="$(launchctl print "gui/$(id -u)/$1" 2>/dev/null)" || rc=$?
  if [[ "${rc}" -eq 0 ]]; then
    printf '%s\n' "${out}" | grep -E '^[[:space:]]*(label|program|path|type|domain|working directory|stdout path|stderr path) =' | LC_ALL=C sort
    printf '%s\n' "${out}" | awk '/^[[:space:]]*arguments = \{/{f=1;next} f&&/^[[:space:]]*\}/{f=0} f'  # argument order matters: not sorted
    printf 'environment %s\n' "$(printf '%s\n' "${out}" | awk '/^[[:space:]]*environment = \{/{f=1;next} f&&/^[[:space:]]*\}/{f=0} f' | LC_ALL=C sort | digest)"
    echo "registered $1"
  elif [[ "${rc}" -eq 113 ]]; then
    echo "not-registered $1"
  else
    echo "launchctl could not read $1 (exit ${rc})" >&2
    return 1
  fi
}
agents_digest() {
  [[ -d "${AGENTS}" ]] || { echo absent; return 0; }
  find "${AGENTS}" -name 'com.hearth*' -exec shasum -a 256 {} + | LC_ALL=C sort | digest
}
fingerprint() {
  case "$1" in
    app) if [[ -e "${LIVE_APP}" ]]; then tree_digest "${LIVE_APP}"; else echo absent; fi ;;
    data) data_digest ;;
    agents) agents_digest ;;
    registration) { registration_of com.hearth.daemon && registration_of com.hearth.nb; } | digest ;;
  esac
}
snapshot_live() {
  local p key now changed=""
  for p in app data agents registration; do
    key="BEFORE_${p}"
    now="$(fingerprint "$p")" || die "cannot read the live Hearth ${p} completely $1"
    if [[ "$1" == "before install" ]]; then
      printf -v "${key}" '%s' "${now}"
    elif [[ "${now}" != "${!key}" ]]; then
      changed+=" $p"
    fi
  done
  [[ -z "${changed}" ]] || die "live Hearth changed $1:${changed}"
  if [[ "$1" != "before install" ]]; then log "Live Hearth app, data, LaunchAgent files and registration are unchanged $1"; fi
}
snapshot_live "before install"

log "Fetching origin/main"
git -C "${REPO}" fetch --quiet origin +refs/heads/main:refs/remotes/origin/main
SHA="$(git -C "${REPO}" rev-parse --verify origin/main)"
log "Commit ${SHA}"

verify_isolation() {
  local app="$1" what="$2" exe="$1/Contents/MacOS/Hearth"
  [[ -f "${exe}" && -x "${exe}" ]] && grep -aq "${MARKER}" "${exe}" || die "${what} has no isolated test launcher; refusing"
  [[ "$("${PLISTBUDDY}" -c "Print :HearthSideBySideTest" "${app}/Contents/Info.plist" 2>/dev/null || true)" == "true" ]] || die "${what} lacks the test identity key; refusing"
  [[ "$(bundle_id_of "${app}")" == "${BUNDLE_ID}" ]] || die "${what} bundle identifier is not ${BUNDLE_ID}; refusing"
  codesign -d --entitlements :- "${app}" 2>/dev/null | tr -d '[:space:]' | grep '<key>com.apple.security.app-sandbox</key><true/>' >/dev/null \
    || die "${what} is not signed with App Sandbox; refusing"
  codesign --verify --deep --strict "${app}"
}

revision_of() {
  local revision_file="${1}/Contents/Resources/source-revision.txt"
  [[ -f "${revision_file}" ]] && tr -d '[:space:]' < "${revision_file}" || true
}
model_of() { "${PLISTBUDDY}" -c "Print :HearthTestModel" "$1/Contents/Info.plist" 2>/dev/null || true; }

if [[ "$(revision_of "${DEST}")" == "${SHA}" && "$(model_of "${DEST}")" == "${MODEL}" ]]; then
  log "${APP_NAME} already at this commit; keeping the existing copy"
else
  require_stopped
  WORK="$(mktemp -d "${TMPDIR:-/tmp}/hearth-test-build.XXXXXX")"
  STAGE=""
  cleanup() {
    if [[ -n "${STAGE}" && ! -L "${DEST_DIR}" ]]; then rm -rf "${STAGE}"; fi
    git -C "${REPO}" worktree remove --force "${WORK}/src" >/dev/null 2>&1 || true
    git -C "${REPO}" worktree prune >/dev/null 2>&1 || true
    rm -rf "${WORK}"
  }
  trap cleanup EXIT
  git -C "${REPO}" worktree add --detach --quiet "${WORK}/src" "${SHA}"
  cd "${WORK}/src"

  log "Building the isolated Release bundle (ad hoc)"
  xcodebuild \
    -project HearthApp/Hearth.xcodeproj \
    -scheme Hearth \
    -configuration Release \
    -derivedDataPath "${WORK}/DerivedData" \
    CODE_SIGN_STYLE=Manual \
    CODE_SIGN_IDENTITY="-" \
    DEVELOPMENT_TEAM="" \
    CODE_SIGNING_REQUIRED=NO \
    CODE_SIGNING_ALLOWED=YES \
    ONLY_ACTIVE_ARCH=NO \
    SWIFT_ACTIVE_COMPILATION_CONDITIONS=HEARTH_SIDE_BY_SIDE_TEST \
    build >"${WORK}/xcodebuild.log" 2>&1 || { tail -n 40 "${WORK}/xcodebuild.log" >&2; die "xcodebuild failed"; }
  APP="${WORK}/DerivedData/Build/Products/Release/Hearth.app"
  [[ -d "${APP}" ]] || die "build produced no Hearth.app"

  # The built commit must already carry the isolated launcher; otherwise its executable would start production Hearth.
  grep -aq "${MARKER}" "${APP}/Contents/MacOS/Hearth" || die "origin/main ${SHA} builds the normal Hearth entry point, not the isolated test launcher; nothing installed"
  bash scripts/package-bundled-daemon.sh "${APP}"
  PLIST="${APP}/Contents/Info.plist"
  "${PLISTBUDDY}" -c "Set :CFBundleIdentifier ${BUNDLE_ID}" -c "Set :CFBundleName Hearth Test" "${PLIST}"
  "${PLISTBUDDY}" -c "Add :HearthSideBySideTest bool true" -c "Add :HearthTestModel string ${MODEL}" "${PLIST}"
  cat > "${WORK}/test.entitlements" <<'ENT'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>com.apple.security.app-sandbox</key>
	<true/>
	<key>com.apple.security.network.client</key>
	<true/>
</dict>
</plist>
ENT
  HEARTH_CODE_SIGN_IDENTITY=- \
  HEARTH_CODE_SIGN_ENTITLEMENTS="${WORK}/test.entitlements" \
    bash scripts/codesign-hearth-app.sh "${APP}"
  verify_isolation "${APP}" "built bundle"

  check_destination
  mkdir -p "${DEST_DIR}"
  STAGE="$(mktemp -d "${DEST_DIR}/.hearth-test-stage.XXXXXX")"  # unique to this run; nothing else is removed
  ditto "${APP}" "${STAGE}/${APP_NAME}"
  [[ "$(revision_of "${STAGE}/${APP_NAME}")" == "${SHA}" ]] || die "staged bundle revision does not match ${SHA}; existing install kept"
  verify_isolation "${STAGE}/${APP_NAME}" "staged bundle"
  check_destination
  require_stopped
  rm -rf "${DEST}"
  mv "${STAGE}/${APP_NAME}" "${DEST}"
  rmdir "${STAGE}" && STAGE=""
  cd "${REPO}"
fi

got="$(revision_of "${DEST}")"
[[ "${got}" == "${SHA}" ]] || die "installed source-revision.txt is '${got:-empty}', expected ${SHA}"
verify_isolation "${DEST}" "installed ${APP_NAME}"

[[ "$(model_of "${DEST}")" == "${MODEL}" ]] || die "installed model is not ${MODEL}"
snapshot_live "after install"

if [[ "${LAUNCH}" == true ]]; then
  log "Launching ${APP_NAME}"
  open "${DEST}"
  for _ in $(seq 1 30); do
    app_running && break
    sleep 1
  done
  app_running || die "${APP_NAME} did not start"
  sleep 3  # give any stray startup work time to touch live files
  snapshot_live "after launch"
fi

remote="$(git -C "${REPO}" ls-remote origin refs/heads/main | cut -f1)"
log "Installed: ${DEST}"
log "Installed revision: ${got}"
if [[ "${remote}" == "${got}" ]]; then
  log "MATCH: installed revision is the remote main tip"
else
  log "STALE: remote main is now ${remote:-unknown}; run again to update"
fi
