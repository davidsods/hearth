#!/usr/bin/env bash
# Remove Hearth dev-test install using install-receipt.json (safe, idempotent).
# Does not remove Homebrew, gh, or Xcode CLT.
#
# Default uninstall keeps Telegram secrets and any Ollama model Hearth pulled (fast reinstall).
# Pass --purge or HEARTH_UNINSTALL_PURGE=1 to wipe secrets and run `ollama rm` on the receipt model.
set -euo pipefail

REPO_SLUG="${HEARTH_GITHUB_REPO:-davidsods/hearth}"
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

_hearth_script_self="${BASH_SOURCE[0]:-}"

hearth_load_install_libs() {
  local script_self="${1:-}"
  if [[ -n "${script_self}" ]] && [[ "${script_self}" == *uninstall-dev.sh ]] && [[ -f "${script_self}" ]]; then
    SCRIPT_DIR="$(cd "$(dirname "${script_self}")" && pwd)"
    # shellcheck source=lib/hearth-script-bootstrap.sh
    source "${SCRIPT_DIR}/lib/hearth-script-bootstrap.sh"
    hearth_source_install_receipt_from_checkout
    return 0
  fi
  _HEARTH_PIPE_LIB_TMP="$(mktemp -d)"
  hearth_fetch_script_raw "scripts/lib/hearth-script-bootstrap.sh" "${_HEARTH_PIPE_LIB_TMP}/hearth-script-bootstrap.sh"
  # shellcheck source=/dev/null
  source "${_HEARTH_PIPE_LIB_TMP}/hearth-script-bootstrap.sh"
  hearth_source_install_receipt_piped "${_HEARTH_PIPE_LIB_TMP}"
}

hearth_load_install_libs "${_hearth_script_self}"
APP_BUNDLE_ID="com.hearth.app"
LAUNCH_AGENT_LABEL="com.hearth.daemon"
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
  [[ -n "${APP_PATH}" ]] || APP_PATH="${DEFAULT_APP}"
  [[ -n "${CLONE_DIR}" ]] || CLONE_DIR="${DEFAULT_CLONE}"
}

quit_hearth_app() {
  if pgrep -xq "Hearth" 2>/dev/null; then
    log "Quitting Hearth.app"
    osascript -e 'quit app "Hearth"' 2>/dev/null || true
    sleep 1
    pkill -x "Hearth" 2>/dev/null || true
  fi
}

stop_launch_agent() {
  local plist="${HOME}/Library/LaunchAgents/${LAUNCH_AGENT_LABEL}.plist"
  if [[ -f "${plist}" ]]; then
    log "Stopping LaunchAgent ${LAUNCH_AGENT_LABEL}"
    launchctl bootout "gui/$(id -u)/${LAUNCH_AGENT_LABEL}" 2>/dev/null \
      || launchctl unload -w "${plist}" 2>/dev/null \
      || true
    rm -f "${plist}"
    removed "${plist}"
  fi
}

remove_app_support() {
  if [[ ! -d "${DEFAULT_APP_SUPPORT}" ]]; then
    return 0
  fi
  if [[ "${HEARTH_UNINSTALL_PURGE}" == "1" ]]; then
    log "Removing Application Support (purge — includes Telegram token)"
    hearth_telegram_vault_py purge >/dev/null 2>&1 || true
    rm -rf "${DEFAULT_APP_SUPPORT}"
    removed "${DEFAULT_APP_SUPPORT} (purged)"
    return 0
  fi
  log "Removing Application Support (keeping Telegram token in secrets/)"
  hearth_telegram_vault_py migrate >/dev/null 2>&1 || true
  local entry base
  shopt -s dotglob nullglob
  for entry in "${DEFAULT_APP_SUPPORT}"/*; do
    [[ -e "${entry}" ]] || continue
    base="$(basename "${entry}")"
    if [[ "${base}" == "secrets" ]]; then
      continue
    fi
    rm -rf "${entry}"
    removed "${entry}"
  done
  shopt -u dotglob nullglob
  if [[ ! -d "${DEFAULT_APP_SUPPORT}/secrets" ]]; then
    note "no Telegram secrets to keep"
  else
    note "${DEFAULT_APP_SUPPORT}/secrets (Telegram token — 0600)"
  fi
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
  if [[ ! -f "${marker}" && "${CLONE_MANAGED}" != "1" ]]; then
    warn "Clone ${CLONE_DIR} has no installer marker — not removing (set HEARTH_UNINSTALL_REMOVE_CLONE=1 to override)."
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
  if [[ "${HEARTH_UNINSTALL_PURGE}" != "1" ]]; then
    note "Kept local model ${OLLAMA_MODEL} (remove with --purge)"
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
  if brew list python@3.12 >/dev/null 2>&1; then
    log "Removing python@3.12 installed for Hearth venv"
    HOMEBREW_NO_AUTO_UPDATE=1 brew uninstall --formula python@3.12 2>/dev/null || warn "brew uninstall python@3.12 failed"
    removed "python@3.12 (brew)"
  fi
}

remove_legacy_token_files() {
  if [[ "${HEARTH_UNINSTALL_PURGE}" == "1" ]]; then
    hearth_telegram_vault_py purge >/dev/null 2>&1 || true
    if [[ -f "${HEARTH_TOKEN_PRESERVE_PATH}" ]]; then
      rm -f "${HEARTH_TOKEN_PRESERVE_PATH}"
      removed "${HEARTH_TOKEN_PRESERVE_PATH}"
    fi
    return 0
  fi
  # Vault is canonical; drop legacy ~/.hearth copy after migrate.
  hearth_telegram_vault_py migrate >/dev/null 2>&1 || true
  if [[ -f "${HEARTH_TOKEN_PRESERVE_PATH}" ]]; then
    rm -f "${HEARTH_TOKEN_PRESERVE_PATH}"
    removed "${HEARTH_TOKEN_PRESERVE_PATH} (migrated to Application Support secrets)"
  fi
  if [[ -d "${HOME}/.hearth" ]] && [[ -z "$(ls -A "${HOME}/.hearth" 2>/dev/null || true)" ]]; then
    rmdir "${HOME}/.hearth" 2>/dev/null || true
  fi
}

print_summary() {
  cat <<EOF

────────────────────────────────────────
Hearth uninstall finished

Receipt: $([[ "${HAS_RECEIPT}" == "1" ]] && echo "used $(hearth_receipt_path)" || echo "none — conservative defaults")

Homebrew, gh, and Xcode CLT were not touched.
Reinstall (Telegram token + Ollama model kept unless you used --purge):
  gh api repos/${REPO_SLUG}/contents/scripts/install-dev.sh -H 'Accept: application/vnd.github.raw' | bash

Full wipe (Telegram vault + Ollama model from receipt):
  …/uninstall-dev.sh --purge   (or HEARTH_UNINSTALL_PURGE=1)

Guide: https://github.com/${REPO_SLUG}/blob/main/docs/test-on-your-mac.md
────────────────────────────────────────
EOF
}

print_uninstall_help() {
  cat <<EOF
Hearth uninstall (receipt-driven, idempotent)

  uninstall-dev.sh [--purge] [--help]

  --purge   Remove Telegram secrets and the Ollama model Hearth pulled (if tracked in receipt).
            Default: keep both for a faster reinstall.

  Env: HEARTH_UNINSTALL_PURGE=1, HEARTH_UNINSTALL_REMOVE_CLONE=1, HEARTH_UNINSTALL_DRY_RUN=1
EOF
}

parse_uninstall_args() {
  local arg
  for arg in "$@"; do
    case "${arg}" in
      --purge) HEARTH_UNINSTALL_PURGE=1 ;;
      --help|-h)
        print_uninstall_help
        exit 0
        ;;
    esac
  done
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
  quit_hearth_app
  stop_launch_agent
  remove_app_support
  remove_app
  remove_prefs_caches
  remove_clone
  remove_ollama_model
  remove_ollama_if_installed_by_hearth
  remove_brew_python_if_installed
  remove_legacy_token_files
  print_summary
}

main "$@"