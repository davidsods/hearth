#!/usr/bin/env bash
# Remove Hearth dev-test install using install-receipt.json (safe, idempotent).
# Does not remove Homebrew, gh, or Xcode CLT unless remove-everything mode tracks them.
#
# Modes (HEA-35):
#   --keep-data            Uninstall app + LaunchAgent; keep hearth.db, prefs, Telegram, logs.
#   --remove-everything    Full wipe (alias: --purge, HEARTH_UNINSTALL_PURGE=1).
#   Interactive menu when run from a TTY with no mode flag.
#   --yes                  Skip confirmation (required for scripts / CI non-interactive).
#   --remove-ollama-models Explicitly delete receipt-tracked Ollama model (remove-everything only).
set -euo pipefail

REPO_SLUG="${HEARTH_GITHUB_REPO:-davidsods/hearth}"
_hearth_script_self="${BASH_SOURCE[0]:-}"
_HEARTH_PIPE_LIB_TMP=""

hearth_fetch_script_raw() {
  local repo_path="$1"
  local dest="$2"
  local api="repos/${REPO_SLUG}/contents/${repo_path}"
  local ref_q=""
  if [[ -n "${HEARTH_GITHUB_REF:-}" ]]; then
    ref_q="?ref=${HEARTH_GITHUB_REF}"
  fi
  if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
    if [[ -n "${HEARTH_GITHUB_REF:-}" ]]; then
      gh api "${api}?ref=${HEARTH_GITHUB_REF}" -H 'Accept: application/vnd.github.raw' >"${dest}"
    else
      gh api "${api}" -H 'Accept: application/vnd.github.raw' >"${dest}"
    fi
    return 0
  fi
  if [[ -n "${GITHUB_TOKEN:-}" ]]; then
    curl -fsSL \
      -H "Accept: application/vnd.github.raw" \
      -H "Authorization: Bearer ${GITHUB_TOKEN}" \
      -H "X-GitHub-Api-Version: 2022-11-28" \
      "https://api.github.com/${api}${ref_q}" \
      -o "${dest}"
    return 0
  fi
  printf 'error: need gh auth or GITHUB_TOKEN to load %s when script is piped to bash\n' "${repo_path}" >&2
  return 1
}

hearth_load_install_libs() {
  local script_self="${1:-}"
  if [[ -n "${script_self}" ]] && [[ "${script_self}" == *uninstall-dev.sh ]] && [[ -f "${script_self}" ]]; then
    SCRIPT_DIR="$(cd "$(dirname "${script_self}")" && pwd)"
    # shellcheck source=lib/hearth-script-bootstrap.sh
    source "${SCRIPT_DIR}/lib/hearth-script-bootstrap.sh"
    hearth_source_install_receipt_from_checkout
    # shellcheck source=lib/hearth-uninstall-lib.sh
    source "${SCRIPT_DIR}/lib/hearth-uninstall-lib.sh"
    return 0
  fi
  _HEARTH_PIPE_LIB_TMP="$(mktemp -d)"
  hearth_fetch_script_raw "scripts/lib/hearth-script-bootstrap.sh" "${_HEARTH_PIPE_LIB_TMP}/hearth-script-bootstrap.sh"
  hearth_fetch_script_raw "scripts/lib/hearth-uninstall-lib.sh" "${_HEARTH_PIPE_LIB_TMP}/hearth-uninstall-lib.sh"
  # shellcheck source=/dev/null
  source "${_HEARTH_PIPE_LIB_TMP}/hearth-script-bootstrap.sh"
  hearth_source_install_receipt_piped "${_HEARTH_PIPE_LIB_TMP}"
  # shellcheck source=/dev/null
  source "${_HEARTH_PIPE_LIB_TMP}/hearth-uninstall-lib.sh"
}

hearth_load_install_libs "${_hearth_script_self}"
APP_BUNDLE_ID="com.hearth.app"
LAUNCH_AGENT_LABEL="com.hearth.daemon"
NB_LAUNCH_AGENT_LABEL="com.hearth.nb"
DEFAULT_APP="/Applications/Hearth.app"
DEFAULT_CLONE="${HEARTH_REPO_DIR:-${HOME}/hearth}"
DEFAULT_APP_SUPPORT="${HOME}/Library/Application Support/Hearth"
FORCE_CLONE="${HEARTH_UNINSTALL_REMOVE_CLONE:-0}"
HEARTH_UNINSTALL_PURGE="${HEARTH_UNINSTALL_PURGE:-0}"

log() { printf '==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
note() { printf '    left in place: %s\n' "$*"; }
removed() { printf '    removed: %s\n' "$*"; }

has_cmd() { command -v "$1" >/dev/null 2>&1; }

on_macos() { [[ "$(uname -s)" == "Darwin" ]]; }

require_macos() {
  on_macos || { warn "Not on macOS — only receipt-free paths will be skipped."; }
}

check_arch() {
  local arch
  arch="$(uname -m)"
  if [[ "${arch}" != "arm64" ]]; then
    warn "Expected Apple Silicon (arm64); found ${arch}. Intel Macs are unsupported in this beta."
  fi
}

load_receipt_or_defaults() {
  if [[ -f "$(hearth_receipt_path)" ]]; then
    RECEIPT_JSON="$(hearth_read_receipt)"
    APP_PATH="$(printf '%s' "${RECEIPT_JSON}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("app_path",""))')"
    CLONE_DIR="$(printf '%s' "${RECEIPT_JSON}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("clone_dir",""))')"
    OLLAMA_INSTALLED_BY_HEARTH="$(printf '%s' "${RECEIPT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("1" if d.get("ollama_installed_by_hearth") else "0")')"
    OLLAMA_METHOD="$(printf '%s' "${RECEIPT_JSON}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("ollama_install_method",""))')"
    OLLAMA_MODEL="$(printf '%s' "${RECEIPT_JSON}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("ollama_model_pulled",""))')"
    MODEL_PULLED_BY_HEARTH="$(printf '%s' "${RECEIPT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("1" if d.get("ollama_model_pulled_by_hearth") else "0")')"
    CLONE_MANAGED="$(printf '%s' "${RECEIPT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("1" if d.get("clone_managed_by_hearth") else "0")')"
    BREW_PYTHON_INSTALLED="$(printf '%s' "${RECEIPT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("1" if d.get("brew_python_installed_by_hearth") else "0")')"
    HAS_RECEIPT=1
  else
    warn "No install receipt at $(hearth_receipt_path) — using defaults and only removing known Hearth paths."
    APP_PATH="${DEFAULT_APP}"
    CLONE_DIR="${DEFAULT_CLONE}"
    OLLAMA_INSTALLED_BY_HEARTH=0
    OLLAMA_METHOD=""
    OLLAMA_MODEL=""
    MODEL_PULLED_BY_HEARTH=0
    CLONE_MANAGED=0
    BREW_PYTHON_INSTALLED=0
    HAS_RECEIPT=0
  fi
  APP_PATH="${HEARTH_UNINSTALL_APP_PATH:-${APP_PATH:-${DEFAULT_APP}}}"
  [[ -n "${CLONE_DIR}" ]] || CLONE_DIR="${DEFAULT_CLONE}"
}

safe_removal_path() {
  local path="$1"
  [[ "${path}" == /* && "${path}/" != *//* && "${path}/" != */../* && "${path}/" != */./* ]] || return 1
  while [[ -n "${path}" ]]; do
    [[ ! -L "${path}" ]] || return 1
    path="${path%/*}"
  done
}

validate_app_path() {
  local info="${APP_PATH}/Contents/Info.plist"
  if safe_removal_path "${info}" && [[ "${APP_PATH}" == *.app ]]; then
    [[ -e "${APP_PATH}" ]] || return 0
    [[ -f "${info}" ]] && python3 -c 'import plistlib, sys; sys.exit(plistlib.load(open(sys.argv[1], "rb")).get("CFBundleIdentifier") != sys.argv[2])' \
      "${info}" "${APP_BUNDLE_ID}" 2>/dev/null && return 0
  fi
  warn "Refusing to remove an unsafe or unrecognized Hearth app path: ${APP_PATH}"
  return 1
}

quit_hearth_app() {
  if pgrep -xq "Hearth" 2>/dev/null; then
    log "Quitting Hearth.app"
    osascript -e 'quit app "Hearth"' 2>/dev/null || true
    sleep 1
    pkill -x "Hearth" 2>/dev/null || true
  fi
}

stop_one_launch_agent() {
  local label="$1"
  local plist="${HOME}/Library/LaunchAgents/${label}.plist"
  local domain
  domain="gui/$(id -u)/${label}"
  launchctl enable "${domain}" 2>/dev/null || true
  log "Stopping LaunchAgent ${label}"
  if ! launchctl bootout "${domain}" 2>/dev/null; then
    [[ ! -f "${plist}" ]] || launchctl unload -w "${plist}" 2>/dev/null || true
    if launchctl print "${domain}" >/dev/null 2>&1; then
      warn "LaunchAgent ${label} is still loaded after bootout failed."
      return 1
    fi
  fi
  if [[ -f "${plist}" ]]; then
    rm -f "${plist}" || return 1
    removed "${plist}"
  fi
}

stop_launch_agent() {
  local failed=0
  stop_one_launch_agent "${LAUNCH_AGENT_LABEL}" || failed=1
  stop_one_launch_agent "${NB_LAUNCH_AGENT_LABEL}" || failed=1
  return "${failed}"
}

remove_app_support_purge() {
  if [[ ! -d "${DEFAULT_APP_SUPPORT}" ]]; then
    return 0
  fi
  log "Removing Application Support (purge — includes Telegram token)"
  hearth_telegram_vault_py purge >/dev/null 2>&1 || true
  rm -rf "${DEFAULT_APP_SUPPORT}"
  removed "${DEFAULT_APP_SUPPORT} (purged)"
}

remove_app() {
  if [[ -d "${APP_PATH}" ]]; then
    log "Removing Hearth.app"
    rm -rf "${APP_PATH}"
    removed "${APP_PATH}"
  fi
}

remove_prefs_caches() {
  local prefs="${HOME}/Library/Preferences/${APP_BUNDLE_ID}.plist"
  local caches="${HOME}/Library/Caches/${APP_BUNDLE_ID}"
  local saved="${HOME}/Library/Saved Application State/${APP_BUNDLE_ID}.savedState"
  for p in "${prefs}" "${caches}" "${saved}"; do
    if [[ -e "${p}" ]]; then
      rm -rf "${p}"
      removed "${p}"
    fi
  done
  if has_cmd defaults; then
    defaults delete "${APP_BUNDLE_ID}" hearth.preservedTelegramToken 2>/dev/null || true
    defaults delete "${APP_BUNDLE_ID}" 2>/dev/null || true
  fi
}

clone_safe_to_remove() {
  [[ -d "${CLONE_DIR}" ]] || return 1
  local marker="${CLONE_DIR}/${HEARTH_INSTALLER_MARKER}"
  if [[ "${CLONE_MANAGED}" != "1" ]]; then
    if [[ -f "${marker}" ]]; then
      warn "Clone ${CLONE_DIR} has an old installer marker but the receipt says it is not Hearth-managed — not removing."
    else
      warn "Clone ${CLONE_DIR} is not Hearth-managed — not removing."
    fi
    return 1
  fi
  if ! safe_removal_path "${CLONE_DIR}" || [[ ! -d "${CLONE_DIR}/.git" || ! -f "${marker}" || -L "${marker}" ]]; then
    warn "Refusing to remove an unsafe or unrecognized installer clone path: ${CLONE_DIR}"
    return 1
  fi
  if has_cmd git && [[ -d "${CLONE_DIR}/.git" ]]; then
    if [[ -n "$(git -C "${CLONE_DIR}" status --porcelain 2>/dev/null)" ]]; then
      if [[ "${FORCE_CLONE}" != "1" ]]; then
        warn "Clone ${CLONE_DIR} has uncommitted changes — not removing (set HEARTH_UNINSTALL_REMOVE_CLONE=1 to override)."
        return 1
      fi
      warn "Removing clone despite uncommitted changes (HEARTH_UNINSTALL_REMOVE_CLONE=1)."
    fi
  fi
  return 0
}

remove_clone() {
  if ! clone_safe_to_remove; then
    note "${CLONE_DIR} (git checkout)"
    return 0
  fi
  log "Removing installer clone ${CLONE_DIR}"
  rm -rf "${CLONE_DIR}"
  removed "${CLONE_DIR}"
}

remove_ollama_model() {
  [[ "${MODEL_PULLED_BY_HEARTH}" == "1" && -n "${OLLAMA_MODEL}" ]] || return 0
  if [[ "${HEARTH_UNINSTALL_REMOVE_OLLAMA_MODELS}" != "1" ]]; then
    note "Kept local model ${OLLAMA_MODEL} (pass --remove-ollama-models to delete)"
    return 0
  fi
  has_cmd ollama || return 0
  log "Removing Ollama model pulled by installer: ${OLLAMA_MODEL}"
  ollama rm "${OLLAMA_MODEL}" 2>/dev/null || warn "Could not remove model ${OLLAMA_MODEL}"
  removed "ollama model ${OLLAMA_MODEL}"
}

remove_ollama_if_installed_by_hearth() {
  [[ "${OLLAMA_INSTALLED_BY_HEARTH}" == "1" ]] || {
    note "Ollama (pre-existing or not tracked)"
    return 0
  }
  if [[ "${OLLAMA_METHOD}" == "brew" ]] && has_cmd brew; then
    log "Removing Ollama (installed by Hearth via Homebrew)"
    HOMEBREW_NO_AUTO_UPDATE=1 brew services stop ollama 2>/dev/null || true
    HOMEBREW_NO_AUTO_UPDATE=1 brew uninstall --formula ollama 2>/dev/null || warn "brew uninstall ollama failed"
    removed "ollama (brew)"
  elif [[ -d /Applications/Ollama.app ]]; then
    log "Removing Ollama.app (installed by Hearth via DMG)"
    rm -rf /Applications/Ollama.app
    removed "/Applications/Ollama.app"
  fi
}

remove_brew_python_if_installed() {
  [[ "${BREW_PYTHON_INSTALLED}" == "1" ]] && has_cmd brew || return 0
  local formula
  for formula in python@3.13 python@3.12; do
    if brew list "${formula}" >/dev/null 2>&1; then
      log "Removing ${formula} installed for Hearth venv"
      HOMEBREW_NO_AUTO_UPDATE=1 brew uninstall --formula "${formula}" 2>/dev/null || warn "brew uninstall ${formula} failed"
      removed "${formula} (brew)"
    fi
  done
}

remove_legacy_token_files() {
  hearth_telegram_vault_py purge >/dev/null 2>&1 || true
  if [[ -f "${HEARTH_TOKEN_PRESERVE_PATH}" ]]; then
    rm -f "${HEARTH_TOKEN_PRESERVE_PATH}"
    removed "${HEARTH_TOKEN_PRESERVE_PATH}"
  fi
  if [[ -d "${HOME}/.hearth" ]] && [[ -z "$(ls -A "${HOME}/.hearth" 2>/dev/null || true)" ]]; then
    rmdir "${HOME}/.hearth" 2>/dev/null || true
  fi
}

run_keep_data() {
  quit_hearth_app
  stop_launch_agent
  remove_app
}

run_remove_everything() {
  HEARTH_UNINSTALL_PURGE=1
  quit_hearth_app
  stop_launch_agent
  if hearth_uninstall_data_protection_active; then
    hearth_uninstall_purge_data_protection "${APP_PATH}/Contents/Helpers/HearthNBHost.app/Contents/MacOS/HearthNBHost"
  fi
  hearth_uninstall_purge_keychain_items
  if on_macos; then
    remove_protected_runtime
  fi
  remove_app_support_purge
  remove_app
  remove_prefs_caches
  remove_clone
  remove_ollama_model
  remove_ollama_if_installed_by_hearth
  remove_brew_python_if_installed
  remove_legacy_token_files
}

remove_protected_runtime() {
  local releases="${HEARTH_PROTECTED_SUPPORT}/releases"
  if ! safe_removal_path "${releases}" || [[ -e "${releases}" && ! -d "${releases}" ]]; then
    warn "Refusing to remove an unsafe protected runtime path: ${releases}"
    return 1
  fi
  [[ -d "${releases}" ]] || return 0
  log "Removing protected hearth-nb releases (including release receipts)"
  if [[ "${EUID}" != "0" && "$(stat -f '%u' "${releases}")" == "0" ]]; then
    sudo /bin/rm -rf "${releases}"
  else
    /bin/rm -rf "${releases}"
  fi
}

print_summary() {
  cat <<EOF

────────────────────────────────────────
Hearth uninstall finished (${HEARTH_UNINSTALL_MODE})

Receipt: $([[ "${HAS_RECEIPT}" == "1" ]] && echo "used $(hearth_receipt_path)" || echo "none — conservative defaults")

Homebrew, gh, and Xcode CLT were not touched (except formulas the installer added in remove-everything mode).
Reinstall (data kept after --keep-data, or fresh after --remove-everything):
  gh api repos/${REPO_SLUG}/contents/scripts/install-dev.sh -H 'Accept: application/vnd.github.raw' | bash

Modes:
  …/uninstall-dev.sh --keep-data [--yes]
  …/uninstall-dev.sh --remove-everything [--yes] [--remove-ollama-models]

Guide: https://github.com/${REPO_SLUG}/blob/main/docs/test-on-your-mac.md
────────────────────────────────────────
EOF
}

print_uninstall_help() {
  cat <<EOF
Hearth uninstall / reset (receipt-driven, idempotent)

  uninstall-dev.sh [--keep-data | --remove-everything] [--yes] [--plan] [--help]

  --keep-data              Remove Hearth.app + LaunchAgent only; keep data & Telegram.
  --remove-everything      Full wipe (same as --purge).
  --purge                  Alias for --remove-everything (HEA-21 compat).
  --remove-ollama-models   With remove-everything: delete receipt-tracked model.
  --yes                    Skip confirmation (required for piped/non-TTY runs).
  --plan                   Print plan only (no changes).

  Env: HEARTH_UNINSTALL_PURGE=1, HEARTH_UNINSTALL_MODE=keep-data|remove-everything,
       HEARTH_UNINSTALL_YES=1, HEARTH_UNINSTALL_REMOVE_CLONE=1, HEARTH_UNINSTALL_DRY_RUN=1
EOF
}

parse_uninstall_args() {
  local arg
  for arg in "$@"; do
    case "${arg}" in
      --keep-data) HEARTH_UNINSTALL_MODE="keep-data"; HEARTH_UNINSTALL_PURGE=0 ;;
      --remove-everything|--purge)
        HEARTH_UNINSTALL_MODE="remove-everything"
        HEARTH_UNINSTALL_PURGE=1
        ;;
      --yes|-y) HEARTH_UNINSTALL_YES=1 ;;
      --plan) HEARTH_UNINSTALL_PLAN_ONLY=1 ;;
      --remove-ollama-models) HEARTH_UNINSTALL_REMOVE_OLLAMA_MODELS=1 ;;
      --help|-h)
        print_uninstall_help
        exit 0
        ;;
    esac
  done
  if [[ -n "${HEARTH_UNINSTALL_MODE:-}" ]]; then
    export HEARTH_UNINSTALL_MODE
  fi
}

resolve_mode_for_run() {
  if hearth_uninstall_resolve_mode; then
    return 0
  fi
  if hearth_uninstall_interactive_choose_mode; then
    export HEARTH_UNINSTALL_MODE
    return 0
  fi
  print_uninstall_help >&2
  return 1
}

main() {
  parse_uninstall_args "$@"
  if [[ "${HEARTH_UNINSTALL_DRY_RUN:-0}" == "1" ]]; then
    log "Dry run: uninstall libraries loaded"
    printf 'receipt path: %s\n' "$(hearth_receipt_path)"
    exit 0
  fi
  require_macos
  check_arch
  load_receipt_or_defaults
  resolve_mode_for_run
  hearth_uninstall_prompt_ollama_models
  hearth_uninstall_confirm "${HEARTH_UNINSTALL_MODE}" || exit 1
  if [[ "${HEARTH_UNINSTALL_PLAN_ONLY}" == "1" ]]; then
    exit 0
  fi
  validate_app_path
  case "${HEARTH_UNINSTALL_MODE}" in
    keep-data) run_keep_data ;;
    remove-everything) run_remove_everything ;;
    *)
      warn "Unknown mode ${HEARTH_UNINSTALL_MODE}"
      exit 1
      ;;
  esac
  hearth_uninstall_verify_results "${HEARTH_UNINSTALL_MODE}" || exit 1
  print_summary
}

main "$@"
