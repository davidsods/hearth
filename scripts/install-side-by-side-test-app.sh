#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/codesign-hearth-app.sh
source "${SCRIPT_DIR}/codesign-hearth-app.sh"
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
MAILBOX="hea99-mailbox.json"
MAIL_SETTING="HearthTestSyntheticMail"
TRIP_DOCUMENT="hea360-trip-constraints.json"
PERSONAL_SOURCES="hea795-personal-sources.json"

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

manifest() { python3 - "$1" "$2" 2>/dev/null <<'PY'
import hashlib, os, stat, sys
from pathlib import Path
kind, arg = sys.argv[1], Path(sys.argv[2])
VOLATILE = {"logs/hearth-daemon.stderr.log", "data/launchd-snapshot-history.json", "data/runtime-status.json"}
if kind == "data":
    root = None
    for entry in (arg, *arg.parents):
        try:
            entry.lstat()
        except FileNotFoundError:
            continue
        resolved = entry.resolve(strict=True)
        if entry == arg:
            root = resolved
        break
    if root is None:
        print("absent"); sys.exit(0)
    if not root.is_dir() or root.is_symlink():
        sys.exit(1)
elif not os.path.lexists(arg):
    print("absent"); sys.exit(0)
else:
    root = arg
out = ['.\troot\t' + hashlib.sha256(str(root).encode()).hexdigest()] if kind == 'data' else []
for base, dirs, files in os.walk(root, onerror=lambda e: (_ for _ in ()).throw(e)):
    for name in dirs + files:
        p, rel = os.path.join(base, name), os.path.relpath(os.path.join(base, name), root)
        st = os.lstat(p)
        if kind == "agents" and not name.startswith("com.hearth"):
            continue
        if stat.S_ISLNK(st.st_mode):
            venv_python = rel in {f"{v}/bin/{name}" for v in ("venv", "venv-nb")} and name.startswith("python") and not os.path.isdir(p)
            if kind == "data" and not venv_python:
                print(f"symlink {rel}", file=sys.stderr); sys.exit(1)
            what = "-> " + os.readlink(p).replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t")
        elif stat.S_ISREG(st.st_mode) and not (kind == "data" and rel in VOLATILE):
            what = hashlib.sha256(open(p, "rb").read()).hexdigest()
        else:
            what = ""
        out.append(f"{rel.replace(chr(92), chr(92)*2).replace(chr(10), chr(92)+chr(110)).replace(chr(9), chr(92)+chr(116))}\t{stat.filemode(st.st_mode)}\t{what}")
print("\n".join(sorted(out)))
PY
}
registration_of() {
  local out rc=0
  out="$(launchctl print "gui/$(id -u)/$1" 2>/dev/null)" || rc=$?
  if [[ "${rc}" -eq 0 ]]; then
    printf '%s\n' "${out}" | grep -E '^[[:space:]]*(label|program|path|type|domain|working directory|stdout path|stderr path) =' | LC_ALL=C sort
    printf '%s\n' "${out}" | awk '/^[[:space:]]*arguments = \{/{f=1;next} f&&/^[[:space:]]*\}/{f=0} f'  # argument order matters: not sorted
    printf 'environment %s\n' "$(printf '%s\n' "${out}" | awk '/^[[:space:]]*environment = \{/{f=1;next} f&&/^[[:space:]]*\}/{f=0} f' | LC_ALL=C sort | shasum -a 256)"
    echo "registered $1"
  elif [[ "${rc}" -eq 113 ]]; then
    echo "not-registered $1"
  else
    echo "launchctl could not read $1 (exit ${rc})" >&2
    return 1
  fi
}
fingerprint() {
  case "$1" in
    app) manifest app "${LIVE_APP}" ;;
    data) manifest data "${LIVE_SUPPORT}" ;;
    agents) manifest agents "${AGENTS}" ;;
    registration) { registration_of com.hearth.daemon && registration_of com.hearth.nb; } | shasum -a 256 ;;
  esac
}
snapshot_live() {
  local p key now changed="" paths=""
  for p in app data agents registration; do
    key="BEFORE_${p}"
    now="$(fingerprint "$p")" || die "cannot read the live Hearth ${p} completely $1"
    if [[ "$1" == "before install" ]]; then
      printf -v "${key}" '%s' "${now}"
    elif [[ "${now}" != "${!key}" ]]; then
      changed+=" $p"
      if [[ "${p}" == registration ]]; then paths+=$'  registration\n'; continue; fi
      paths+="$(diff <(printf '%s\n' "${!key}") <(printf '%s\n' "${now}") | awk -F '\t' '/^[<>] / {print substr($1, 3)}' | LC_ALL=C sort -u | sed "s|^|  ${p}: |" || true)"$'\n'
    fi
  done
  if [[ -n "${changed}" ]]; then printf '%s' "${paths}" >&2; die "live Hearth changed $1:${changed}"; fi
  if [[ "$1" != "before install" ]]; then log "Live Hearth app, data, LaunchAgent files and registration are unchanged $1"; fi
}
PREVIOUS=""
snapshot_live "before install"

log "Fetching origin/main"
git -C "${REPO}" fetch --quiet origin +refs/heads/main:refs/remotes/origin/main
SHA="$(git -C "${REPO}" rev-parse --verify origin/main)"
log "Commit ${SHA}"

verify_isolation() {
  local app="$1" what="$2" exe="$1/Contents/MacOS/Hearth" arch python
  if [[ ! -f "${exe}" || ! -x "${exe}" ]] || ! grep -aq "${MARKER}" "${exe}"; then
    die "${what} has no isolated test launcher; refusing"
  fi
  [[ "$("${PLISTBUDDY}" -c "Print :HearthSideBySideTest" "${app}/Contents/Info.plist" 2>/dev/null || true)" == "true" ]] || die "${what} lacks the test identity key; refusing"
  [[ "$(bundle_id_of "${app}")" == "${BUNDLE_ID}" ]] || die "${what} bundle identifier is not ${BUNDLE_ID}; refusing"
  [[ "$("${PLISTBUDDY}" -c "Print :CFBundleExecutable" "${app}/Contents/Info.plist" 2>/dev/null || true)" == "Hearth" ]] \
    || die "${what} does not name Hearth as its launcher; refusing"
  if grep -aq "${MAIL_SETTING}" "${exe}"; then
    [[ -s "${app}/Contents/Resources/${MAILBOX}" && ! -L "${app}/Contents/Resources/${MAILBOX}" ]] \
      || die "${what} lacks the bundled synthetic mailbox; refusing"
  fi
  if grep -aq "${TRIP_DOCUMENT}" "${exe}"; then
    local document="${app}/Contents/Resources/${TRIP_DOCUMENT}"
    [[ -f "${document}" && -s "${document}" && ! -L "${document}" ]] \
      || die "${what} lacks the bundled sample trip document; refusing"
  fi
  if grep -aFq "${PERSONAL_SOURCES}" "${exe}"; then
    local fixture="${app}/Contents/Resources/${PERSONAL_SOURCES}"
    [[ -f "${fixture}" && -s "${fixture}" && ! -L "${fixture}" ]] \
      || die "${what} lacks the bundled synthetic personal sources; refusing"
  fi
  # codesign displays only one slice by default, even when verification checks all slices.
  local architectures
  local -a launcher_arches
  architectures="$(lipo -archs "${exe}" 2>/dev/null)" && read -r -a launcher_arches <<< "${architectures}" \
    && [[ "${#launcher_arches[@]}" -gt 0 ]] || die "${what} has no readable launcher architectures; refusing"
  for arch in "${launcher_arches[@]}"; do
    codesign -d --architecture "${arch}" --entitlements - --xml "${app}" 2>/dev/null | python3 -c '
import sys
from xml.etree import ElementTree

try:
    plist = ElementTree.parse(sys.stdin.buffer).getroot()
except (ElementTree.ParseError, LookupError, ValueError):
    sys.exit(1)

# Validate the XML structure before turning keys into a set, so duplicates cannot collapse.
if plist.tag != "plist" or plist.attrib != {"version": "1.0"} or len(plist) != 1:
    sys.exit(1)
entitlements = plist[0]
if entitlements.tag != "dict" or entitlements.attrib or len(entitlements) != 4:
    sys.exit(1)
if any(node.text and node.text.strip() for node in (plist, entitlements)):
    sys.exit(1)
if any(node.tail and node.tail.strip() for node in plist.iter()):
    sys.exit(1)
if any(node.attrib or len(node) for node in entitlements):
    sys.exit(1)

keys = {"com.apple.security.app-sandbox", "com.apple.security.network.client"}
sys.exit(not (
    all(node.tag == "key" for node in entitlements[::2])
    and {node.text for node in entitlements[::2]} == keys
    and all(node.tag == "true" and not node.text for node in entitlements[1::2])
))
' || die "${what} has invalid launcher entitlements for ${arch}; expected only App Sandbox and the Ollama network client enabled; refusing"
  done
  for arch in arm64 x86_64; do
    python="$(hearth_test_engine_executable "${app}" "${arch}")" \
      || die "${what} hearth-nb Python for ${arch} is missing or outside the bundle, or has the wrong executable type; refusing"
    codesign --verify --strict --architecture "${arch}" "${python}" \
      || die "${what} hearth-nb Python for ${arch} failed signature verification; refusing"
    codesign -d --architecture "${arch}" --entitlements :- "${python}" 2>/dev/null | python3 -c '
import plistlib, sys
from xml.parsers.expat import ExpatError
try:
    entitlements = plistlib.loads(sys.stdin.buffer.read())
except (ValueError, TypeError, ExpatError):
    sys.exit(1)
keys = {"com.apple.security.app-sandbox", "com.apple.security.inherit"}
sys.exit(not (isinstance(entitlements, dict) and entitlements.keys() == keys
              and all(value is True for value in entitlements.values())))
' || die "${what} hearth-nb Python for ${arch} lacks sandbox inheritance entitlements; refusing"
  done
  codesign --verify --deep --strict "${app}"
}

revision_of() {
  local revision_file="${1}/Contents/Resources/source-revision.txt"
  [[ -f "${revision_file}" ]] && tr -d '[:space:]' < "${revision_file}" || true
}
model_of() { "${PLISTBUDDY}" -c "Print :HearthTestModel" "$1/Contents/Info.plist" 2>/dev/null || true; }

if [[ "$(revision_of "${DEST}")" == "${SHA}" && "$(model_of "${DEST}")" == "${MODEL}" ]]; then
  REUSE=true
else
  REUSE=false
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

  DEVDIR="$(xcode-select -p 2>/dev/null || true)"
  if [[ "${DEVDIR}" == */CommandLineTools* && -x "${HEARTH_XCODE_APP:-/Applications/Xcode.app}/Contents/Developer/usr/bin/xcodebuild" ]]; then
    DEVDIR="${HEARTH_XCODE_APP:-/Applications/Xcode.app}/Contents/Developer"
    export DEVELOPER_DIR="${DEVDIR}"
  fi
  if [[ -n "${DEVDIR}" && "${DEVDIR}" != */CommandLineTools* && -x "${DEVDIR}/usr/bin/xcodebuild" ]]; then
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
  FROM_ARTIFACT=false
  else
    FROM_ARTIFACT=true
    log "Xcode is absent; downloading the side-by-side artifact for ${SHA}"
    command -v gh >/dev/null || die "gh is required to download the side-by-side artifact"
    run_id="$(gh run list --repo github.com/davidsods/hearth --workflow side-by-side-test-build.yml --commit "${SHA}" --status success --limit 20 \
      --json databaseId,headSha,conclusion --jq "[.[] | select(.headSha == \"${SHA}\" and .conclusion == \"success\")][0].databaseId // empty")" \
      || die "could not list side-by-side build runs"
    [[ "${run_id}" =~ ^[0-9]+$ ]] || die "no successful side-by-side-test-build run in davidsods/hearth for ${SHA}"
    mkdir -p "${WORK}/artifact"
    gh run download "${run_id}" --repo github.com/davidsods/hearth --name "Hearth-side-by-side-${SHA}" --dir "${WORK}/artifact" \
      || die "could not download Hearth-side-by-side-${SHA} from run ${run_id}"
    ditto -x -k "${WORK}/artifact/Hearth-side-by-side.zip" "${WORK}/artifact/unpacked" || die "could not unpack the side-by-side artifact"
    APP="${WORK}/artifact/unpacked/Hearth.app"
    [[ "$(revision_of "${APP}")" == "${SHA}" ]] || die "artifact revision does not match ${SHA}"
  fi
  [[ -d "${APP}" ]] || die "build produced no Hearth.app"

  # The built commit must already carry the isolated launcher; otherwise its executable would start production Hearth.
  grep -aq "${MARKER}" "${APP}/Contents/MacOS/Hearth" || die "origin/main ${SHA} builds the normal Hearth entry point, not the isolated test launcher; nothing installed"
  [[ "${FROM_ARTIFACT}" == true ]] || bash scripts/package-bundled-daemon.sh "${APP}"
  if [[ -f "evals/fixtures/mail/${MAILBOX}" ]] || grep -aq "${MAIL_SETTING}" "${APP}/Contents/MacOS/Hearth"; then
    cp "evals/fixtures/mail/${MAILBOX}" "${APP}/Contents/Resources/${MAILBOX}" \
      || die "could not stage the synthetic mailbox"
  fi
  if [[ -f "evals/fixtures/research/${TRIP_DOCUMENT}" ]] || grep -aq "${TRIP_DOCUMENT}" "${APP}/Contents/MacOS/Hearth"; then
    cp "evals/fixtures/research/${TRIP_DOCUMENT}" "${APP}/Contents/Resources/${TRIP_DOCUMENT}" \
      || die "could not stage the sample trip document"
  fi
  if grep -aFq "${PERSONAL_SOURCES}" "${APP}/Contents/MacOS/Hearth"; then
    fixture="${APP}/Contents/Resources/${PERSONAL_SOURCES}"
    [[ ! -e "${fixture}" && ! -L "${fixture}" ]] \
      || die "unexpected synthetic personal sources already in the build"
    cp "evals/fixtures/test-copy/${PERSONAL_SOURCES}" "${fixture}" \
      || die "could not stage the synthetic personal sources"
  fi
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
  HEARTH_CODE_SIGN_TEST_ENGINE=1 \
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
  PREVIOUS=""
  if [[ -e "${DEST}" ]]; then
    PREVIOUS="$(mktemp -d "${DEST_DIR}/.hearth-test-previous.XXXXXX")"
    mv "${DEST}" "${PREVIOUS}/${APP_NAME}"
  fi
  if [[ -e "${DEST}" || -L "${DEST}" ]] || ! python3 -c 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' "${STAGE}/${APP_NAME}" "${DEST}"; then
    if [[ -n "${PREVIOUS}" ]] && { [[ -e "${DEST}" || -L "${DEST}" ]] || ! python3 -c 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' "${PREVIOUS}/${APP_NAME}" "${DEST}"; }; then
      die "could not move the new ${APP_NAME} into place; the previous copy is kept at ${PREVIOUS}"
    fi
    rmdir "${PREVIOUS}" 2>/dev/null || true
    die "could not move the new ${APP_NAME} into place; previous copy restored"
  fi
  rmdir "${STAGE}" && STAGE=""
  cd "${REPO}"
fi

got="$(revision_of "${DEST}")"
[[ "${got}" == "${SHA}" ]] || die "installed source-revision.txt is '${got:-empty}', expected ${SHA}"
verify_isolation "${DEST}" "installed ${APP_NAME}"
if [[ "${REUSE}" == true ]]; then
  log "${APP_NAME} already at this commit; keeping the existing copy"
fi

[[ "$(model_of "${DEST}")" == "${MODEL}" ]] || die "installed model is not ${MODEL}"
[[ -z "${PREVIOUS:-}" ]] || rm -rf "${PREVIOUS}"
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
