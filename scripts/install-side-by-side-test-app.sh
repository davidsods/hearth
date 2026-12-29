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
fingerprint() {
  case "$1" in
    app) [[ -e "${LIVE_APP}" ]] && find "${LIVE_APP}" -exec stat -f '%N %z %m' {} + 2>/dev/null | LC_ALL=C sort | digest || echo absent ;;
    data)
      [[ -d "${LIVE_SUPPORT}" ]] || { echo absent; return 0; }
      { find "${LIVE_SUPPORT}" \( -path "${LIVE_SUPPORT}/logs" -o -path "${LIVE_SUPPORT}/data" \) -prune -o -type f -exec shasum -a 256 {} + 2>/dev/null
        find "${LIVE_SUPPORT}/data" 2>/dev/null; } | LC_ALL=C sort | digest ;;
    agents) [[ -d "${AGENTS}" ]] && { find "${AGENTS}" -name 'com.hearth*' -exec shasum -a 256 {} + 2>/dev/null | LC_ALL=C sort | digest; } || echo absent ;;
    registration) { launchctl print "gui/$(id -u)/com.hearth.daemon" >/dev/null 2>&1 && echo registered || echo not-registered; } | digest ;;
  esac
}
PARTS=(app data agents registration)
for p in "${PARTS[@]}"; do printf -v "BEFORE_${p}" '%s' "$(fingerprint "$p")"; done  # bash 3.2 has no associative arrays
compare_live() {
  local changed=""
  local key
  for p in "${PARTS[@]}"; do key="BEFORE_${p}"; [[ "$(fingerprint "$p")" == "${!key}" ]] || changed+=" $p"; done
  [[ -z "${changed}" ]] || die "live Hearth changed after $1:${changed}"
  log "Live Hearth app, data, LaunchAgent files and registration are unchanged after $1"
}

# --- Resolve exact commit of origin/main --------------------------------
log "Fetching origin/main"
git -C "${REPO}" fetch --quiet origin +refs/heads/main:refs/remotes/origin/main
SHA="$(git -C "${REPO}" rev-parse --verify origin/main)"
log "Commit ${SHA}"

installed_revision() {
  local revision_file="${DEST}/Contents/Resources/source-revision.txt"
  [[ -f "${revision_file}" ]] && tr -d '[:space:]' < "${revision_file}" || true
}
running=false
if pgrep -f "${DEST}/Contents/MacOS/" >/dev/null 2>&1; then running=true; fi

if [[ "$(installed_revision)" == "${SHA}" ]]; then
  log "${APP_NAME} already at this commit; keeping the existing copy"
else
  [[ "${running}" == false ]] || die "${APP_NAME} is running; quit it first to replace it"
  WORK="$(mktemp -d "${TMPDIR:-/tmp}/hearth-test-build.XXXXXX")"
  cleanup() {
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

  bash scripts/package-bundled-daemon.sh "${APP}"
  # Identity is set after packaging and before signing, so the signature covers it.
  PLIST="${APP}/Contents/Info.plist"
  "${PLISTBUDDY}" -c "Set :CFBundleIdentifier ${BUNDLE_ID}" -c "Set :CFBundleName Hearth Test" "${PLIST}"
  "${PLISTBUDDY}" -c "Add :HearthSideBySideTest bool true" "${PLIST}"
  HEARTH_CODE_SIGN_IDENTITY=- \
  HEARTH_CODE_SIGN_ENTITLEMENTS="${WORK}/src/HearthApp/Hearth/Hearth.entitlements" \
    bash scripts/codesign-hearth-app.sh "${APP}"
  codesign --verify --deep --strict "${APP}"

  log "Installing ${DEST}"
  mkdir -p "${DEST_DIR}"
  rm -rf "${DEST}.new"
  ditto "${APP}" "${DEST}.new"
  rm -rf "${DEST}"
  mv "${DEST}.new" "${DEST}"
  cd "${REPO}"
fi

# --- Smoke-check the installed bundle, including same-commit reruns -----
got="$(installed_revision)"
[[ "${got}" == "${SHA}" ]] || die "installed source-revision.txt is '${got:-empty}', expected ${SHA}"
[[ -x "${DEST}/Contents/MacOS/Hearth" ]] || die "installed Hearth executable is missing or not executable"
[[ "$(bundle_id_of "${DEST}")" == "${BUNDLE_ID}" ]] || die "installed bundle identifier is not ${BUNDLE_ID}"
codesign --verify --deep --strict "${DEST}"

# --- Model lives in the test copy's own preference domain (not the live .env) ---
defaults write "${BUNDLE_ID}" HearthTestModel -string "${MODEL}"
if [[ "${running}" == true ]]; then log "Restart ${APP_NAME} to use the model setting"; fi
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
