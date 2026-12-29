#!/usr/bin/env bash
# Build origin/main into "~/Applications/Hearth Test.app" (HEA-669).
#
# Run from a dedicated, signed-in standard macOS test account that has no
# connected services (default account name: hearthtest). Reuses the build,
# bundle and ad hoc signing steps of .github/workflows/macos-build.yml.
# Never touches /Applications/Hearth.app or LaunchAgents, and never copies,
# prints or stores credentials.
#
#   scripts/install-current-main-test-app.sh [--model NAME]
#
# Model: qwen4:35b-a3b by default (needs a 48 GB+ Mac); --model or
# HEARTH_TEST_MODEL picks another one. Account: HEARTH_TEST_ACCOUNT.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${HEARTH_REPO:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
ACCOUNT="${HEARTH_TEST_ACCOUNT:-hearthtest}"
DEFAULT_MODEL="qwen4:35b-a3b"
MODEL="${HEARTH_TEST_MODEL:-}"
APP_NAME="Hearth Test.app"
DEST_DIR="${HOME}/Applications"
DEST="${DEST_DIR}/${APP_NAME}"
SUPPORT="${HOME}/Library/Application Support/Hearth"
ENV_FILE="${SUPPORT}/.env"

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
log() { printf '==> %s\n' "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model) MODEL="${2:?--model needs a name}"; shift 2 ;;
    *) die "unknown argument: $1 (usage: $0 [--model NAME])" ;;
  esac
done

# --- Refuse before changing anything ------------------------------------
[[ "$(uname -s)" == "Darwin" ]] || die "needs macOS"
[[ "$(uname -m)" == "arm64" ]] || die "needs an Apple silicon Mac"
user="$(id -un)"
[[ "${user}" == "${ACCOUNT}" ]] || die "run this from the dedicated test account '${ACCOUNT}', not '${user}'"
[[ "$(id -u)" != "0" ]] || die "do not run as root"
if id -Gn | tr ' ' '\n' | grep -qx admin; then
  die "the test account '${user}' must be a standard (non-admin) account"
fi
if [[ -z "${MODEL}" ]]; then
  mem_gb=$(( $(sysctl -n hw.memsize) / 1073741824 ))
  (( mem_gb >= 48 )) || die "default model ${DEFAULT_MODEL} needs a 48 GB+ Mac (this one has ${mem_gb} GB); pass --model"
  MODEL="${DEFAULT_MODEL}"
fi
[[ "${MODEL}" =~ ^[A-Za-z0-9._:/-]+$ ]] || die "invalid model name"
# --- Resolve exact commit of origin/main --------------------------------
log "Fetching origin/main"
git -C "${REPO}" fetch --quiet origin +refs/heads/main:refs/remotes/origin/main
SHA="$(git -C "${REPO}" rev-parse --verify origin/main)"
log "Commit ${SHA}"

installed_revision() {
  local revision_file="${DEST}/Contents/Resources/source-revision.txt"
  [[ -f "${revision_file}" ]] && tr -d '[:space:]' < "${revision_file}" || true
}

installed="$(installed_revision)"
running=false
if pgrep -f "${DEST}/Contents/MacOS/" >/dev/null 2>&1; then
  running=true
fi

if [[ "${installed}" == "${SHA}" ]]; then
  log "${APP_NAME} already at this commit; keeping the existing copy"
else
  if [[ "${running}" == true ]]; then
    die "${APP_NAME} is running; quit it first to replace it"
  fi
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
  HEARTH_CODE_SIGN_IDENTITY=- \
  HEARTH_CODE_SIGN_ENTITLEMENTS="${WORK}/src/HearthApp/Hearth/Hearth.entitlements" \
    bash scripts/codesign-hearth-app.sh "${APP}"
  codesign --verify --deep --strict "${APP}"

  log "Installing ${DEST}"
  mkdir -p "${DEST_DIR}"
  ditto "${APP}" "${DEST}.new"
  rm -rf "${DEST}"
  mv "${DEST}.new" "${DEST}"
  cd "${REPO}"
fi

# --- Smoke-check the installed bundle, including same-commit reruns -----
got="$(installed_revision)"
[[ "${got}" == "${SHA}" ]] || die "installed source-revision.txt is '${got:-empty}', expected ${SHA}"
[[ -x "${DEST}/Contents/MacOS/Hearth" ]] || die "installed Hearth executable is missing or not executable"
codesign --verify --deep --strict "${DEST}"
if [[ "${running}" == true ]]; then
  log "${APP_NAME} is running; verified its installed bundle"
fi

# --- Model choice lives in the test user's own Hearth data folder -------
# The app reads the last nonempty HEARTH_OLLAMA_MODEL assignment. Append only
# that setting in place. The comparison returns a status and emits no values.
(umask 077; mkdir -p "${SUPPORT}"; touch "${ENV_FILE}")
if ! awk -v model="${MODEL}" '
  /^[[:blank:]]*(export[ ][[:blank:]]*)?HEARTH_OLLAMA_MODEL=/ {
    sub(/^[^=]*=[[:space:]]*/, "")
    sub(/[[:space:]]*$/, "")
    if (length($0)) matches = ($0 == model)
  }
  END { exit !matches }
' "${ENV_FILE}"; then
  if [[ -s "${ENV_FILE}" ]] && ! tail -c 1 "${ENV_FILE}" | grep -x '' >/dev/null; then
    printf '\n' >> "${ENV_FILE}"
  fi
  printf 'HEARTH_OLLAMA_MODEL=%s\n' "${MODEL}" >> "${ENV_FILE}"
  if [[ "${running}" == true ]]; then
    log "Restart ${APP_NAME} to use the updated model"
  fi
fi

# --- Verify the installed bundle against the remote main tip ------------
remote="$(git -C "${REPO}" ls-remote origin refs/heads/main | cut -f1)"
log "Installed: ${DEST}"
log "Model: ${MODEL}"
log "Installed revision: ${got}"
if [[ "${remote}" == "${got}" ]]; then
  log "MATCH: installed revision is the remote main tip"
else
  log "STALE: remote main is now ${remote:-unknown}; run again to update"
fi
