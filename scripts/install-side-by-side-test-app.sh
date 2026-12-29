#!/usr/bin/env bash
# Install origin/main as "~/Applications/Hearth Test.app" next to Hearth in the SAME Mac account (HEA-687).
#
# Reuses the build, bundle and ad hoc signing steps of install-current-main-test-app.sh (HEA-669) and
# macos-build.yml. After the build it gives the bundle its own identifier and preference domain and a
# test-only Info.plist key, so HearthApp.swift starts a local-chat-only window with its own data folder
# ("~/Library/Application Support/Hearth Test"). It never touches /Applications/Hearth.app, live data
# or LaunchAgents, and it never copies, prints or stores credentials. Before/after digests prove that.
#
#   scripts/install-side-by-side-test-app.sh [--model NAME] [--launch]
#
# Model: qwen4:35b-a3b by default (needs a 48 GB+ Mac); --model or HEARTH_TEST_MODEL picks another.
# --launch opens the app and compares the live Hearth files again after it starts.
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

# --- Refuse before changing anything ------------------------------------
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
# Destination guards: only our own copy, never the live app or a link to it.
[[ "${DEST}" != "${LIVE_APP}" && "${DEST_DIR}" != "/Applications" ]] || die "refusing to use /Applications"
[[ ! -L "${DEST_DIR}" && ! -L "${DEST}" ]] || die "${DEST} and ${DEST_DIR} must not be symbolic links"
bundle_id_of() { "${PLISTBUDDY}" -c "Print :CFBundleIdentifier" "$1/Contents/Info.plist" 2>/dev/null || true; }
if [[ -e "${DEST}" ]]; then
  [[ "$(bundle_id_of "${DEST}")" == "${BUNDLE_ID}" ]] || die "${DEST} exists but is not the Hearth test copy; not replacing it"
fi

# --- Fingerprints of the live Hearth. Digests only: no contents or environment values leave here ---
digest() { shasum -a 256 | cut -d' ' -f1; }
# Hash every file's contents (logs and data included), link targets, names and modes. Output is one digest.
tree_digest() {
  [[ -e "$1" ]] || { echo absent; return 0; }
  # Errors are not suppressed: an unreadable file fails the snapshot instead of dropping out of it.
  { find "$1" -type f -exec shasum -a 256 {} + &&
    find "$1" -type l -exec sh -c 'for l; do printf "%s -> %s\n" "$l" "$(readlink "$l")"; done' sh {} + &&
    find "$1" -exec stat -f '%N %Sp' {} +; } | LC_ALL=C sort | digest
}
# Stable registration fields of one job only (label, program, path, arguments); never environment values or counters.
registration_of() {
  # Also covers log paths, working directory and a digest of the environment block (values are hashed, never printed).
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
  # A failed hash fails the snapshot; it is never reported as "absent".
  find "${AGENTS}" -name 'com.hearth*' -exec shasum -a 256 {} + | LC_ALL=C sort | digest
}
fingerprint() {
  case "$1" in
    app) tree_digest "${LIVE_APP}" ;;
    data) tree_digest "${LIVE_SUPPORT}" ;;
    agents) agents_digest ;;
    registration) { registration_of com.hearth.daemon && registration_of com.hearth.nb; } | digest ;;
  esac
}
PARTS=(app data agents registration)
for p in "${PARTS[@]}"; do  # bash 3.2 has no associative arrays
  out="$(fingerprint "$p")" || die "cannot read the live Hearth ${p} completely; nothing was changed"
  printf -v "BEFORE_${p}" '%s' "${out}"
done
compare_live() {
  local changed=""
  local key
  local now
  for p in "${PARTS[@]}"; do
    key="BEFORE_${p}"
    now="$(fingerprint "$p")" || die "cannot read the live Hearth ${p} completely after $1"
    [[ "${now}" == "${!key}" ]] || changed+=" $p"
  done
  [[ -z "${changed}" ]] || die "live Hearth changed after $1:${changed}"
  log "Live Hearth app, data, LaunchAgent files and registration are unchanged after $1"
}

# --- Resolve exact commit of origin/main --------------------------------
log "Fetching origin/main"
git -C "${REPO}" fetch --quiet origin +refs/heads/main:refs/remotes/origin/main
SHA="$(git -C "${REPO}" rev-parse --verify origin/main)"
log "Commit ${SHA}"

# Evidence the bundle really starts the isolated test window and is sandboxed. Checked before publish and on reuse.
verify_isolation() {
  local app="$1" what="$2" exe="$1/Contents/MacOS/Hearth"
  [[ -f "${exe}" ]] && grep -aq "${MARKER}" "${exe}" || die "${what} has no isolated test launcher; refusing"
  [[ "$("${PLISTBUDDY}" -c "Print :HearthSideBySideTest" "${app}/Contents/Info.plist" 2>/dev/null || true)" == "true" ]] || die "${what} lacks the test identity key; refusing"
  [[ "$(bundle_id_of "${app}")" == "${BUNDLE_ID}" ]] || die "${what} bundle identifier is not ${BUNDLE_ID}; refusing"
  codesign -d --entitlements :- "${app}" 2>/dev/null | tr -d '[:space:]' | grep -q '<key>com.apple.security.app-sandbox</key><true/>' \
    || die "${what} is not signed with App Sandbox; refusing"
  codesign --verify --deep --strict "${app}"
}

revision_of() {
  local revision_file="${1}/Contents/Resources/source-revision.txt"
  [[ -f "${revision_file}" ]] && tr -d '[:space:]' < "${revision_file}" || true
}
installed_revision() { revision_of "${DEST}"; }
# The model is baked into the signed Info.plist: a sandboxed first launch cannot read defaults written from outside.
model_of() { "${PLISTBUDDY}" -c "Print :HearthTestModel" "$1/Contents/Info.plist" 2>/dev/null || true; }
running=false
if pgrep -f "${DEST}/Contents/MacOS/" >/dev/null 2>&1; then running=true; fi

if [[ "$(installed_revision)" == "${SHA}" && "$(model_of "${DEST}")" == "${MODEL}" ]]; then
  verify_isolation "${DEST}" "existing ${APP_NAME}"
  log "${APP_NAME} already at this commit; keeping the existing copy"
else
  [[ "${running}" == false ]] || die "${APP_NAME} is running; quit it first to replace it"
  WORK="$(mktemp -d "${TMPDIR:-/tmp}/hearth-test-build.XXXXXX")"
  STAGE=""
  cleanup() {
    [[ -z "${STAGE}" ]] || rm -rf "${STAGE}"
    git -C "${REPO}" worktree remove --force "${WORK}/src" >/dev/null 2>&1 || true
    git -C "${REPO}" worktree prune >/dev/null 2>&1 || true
    rm -rf "${WORK}"
  }
  trap cleanup EXIT
  log "Detached worktree"
  git -C "${REPO}" worktree add --detach --quiet "${WORK}/src" "${SHA}"
  cd "${WORK}/src"

  log "Building Release (ad hoc), same flags as macos-build.yml"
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
    build >"${WORK}/xcodebuild.log" 2>&1 || { tail -n 40 "${WORK}/xcodebuild.log" >&2; die "xcodebuild failed"; }
  APP="${WORK}/DerivedData/Build/Products/Release/Hearth.app"
  [[ -d "${APP}" ]] || die "build produced no Hearth.app"

  # The built commit must already carry the isolated launcher; otherwise its executable would start production Hearth.
  grep -aq "${MARKER}" "${APP}/Contents/MacOS/Hearth" || die "origin/main ${SHA} builds the normal Hearth entry point, not the isolated test launcher; nothing installed"
  bash scripts/package-bundled-daemon.sh "${APP}"
  # Identity is set after packaging and before signing, so the signature covers it.
  PLIST="${APP}/Contents/Info.plist"
  "${PLISTBUDDY}" -c "Set :CFBundleIdentifier ${BUNDLE_ID}" -c "Set :CFBundleName Hearth Test" "${PLIST}"
  "${PLISTBUDDY}" -c "Add :HearthSideBySideTest bool true" -c "Add :HearthTestModel string ${MODEL}" "${PLIST}"
  # Test-only entitlements: App Sandbox on (own container), local network client for Ollama, nothing else.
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

  log "Installing ${DEST}"
  mkdir -p "${DEST_DIR}"
  STAGE="$(mktemp -d "${DEST_DIR}/.hearth-test-stage.XXXXXX")"  # unique to this run; nothing else is removed
  ditto "${APP}" "${STAGE}/${APP_NAME}"
  # Validate the staged copy first; the existing install is replaced only by a good one.
  [[ "$(revision_of "${STAGE}/${APP_NAME}")" == "${SHA}" ]] || die "staged bundle revision stamp is '$(revision_of "${STAGE}/${APP_NAME}")', expected ${SHA}; existing install kept"
  [[ -x "${STAGE}/${APP_NAME}/Contents/MacOS/Hearth" ]] || die "staged Hearth executable is missing; existing install kept"
  verify_isolation "${STAGE}/${APP_NAME}" "staged bundle"
  rm -rf "${DEST}"
  mv "${STAGE}/${APP_NAME}" "${DEST}"
  rmdir "${STAGE}" && STAGE=""
  cd "${REPO}"
fi

# --- Smoke-check the installed bundle, including same-commit reruns -----
got="$(installed_revision)"
[[ "${got}" == "${SHA}" ]] || die "installed source-revision.txt is '${got:-empty}', expected ${SHA}"
[[ -x "${DEST}/Contents/MacOS/Hearth" ]] || die "installed Hearth executable is missing or not executable"
[[ "$(bundle_id_of "${DEST}")" == "${BUNDLE_ID}" ]] || die "installed bundle identifier is not ${BUNDLE_ID}"
verify_isolation "${DEST}" "installed ${APP_NAME}"

[[ "$(model_of "${DEST}")" == "${MODEL}" ]] || die "installed model is not ${MODEL}"
compare_live install

if [[ "${LAUNCH}" == true ]]; then
  log "Launching ${APP_NAME}"
  open "${DEST}"
  for _ in $(seq 1 30); do
    pgrep -f "${DEST}/Contents/MacOS/" >/dev/null 2>&1 && break
    sleep 1
  done
  pgrep -f "${DEST}/Contents/MacOS/" >/dev/null 2>&1 || die "${APP_NAME} did not start"
  sleep 3  # give any stray startup work time to touch live files
  compare_live launch
fi

# --- Verify the installed bundle against the remote main tip ------------
remote="$(git -C "${REPO}" ls-remote origin refs/heads/main | cut -f1)"
log "Installed: ${DEST}"
log "Identifier: ${BUNDLE_ID}"
log "Model: ${MODEL}"
log "Installed revision: ${got}"
if [[ "${remote}" == "${got}" ]]; then
  log "MATCH: installed revision is the remote main tip"
else
  log "STALE: remote main is now ${remote:-unknown}; run again to update"
fi
