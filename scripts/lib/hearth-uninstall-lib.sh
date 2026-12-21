#!/usr/bin/env bash
# Shared uninstall planning, confirmation, and verification (HEA-35).
# Sourced by uninstall-dev.sh — not executed directly.

# HEARTH_UNINSTALL_MODE: keep-data | remove-everything
HEARTH_UNINSTALL_MODE="${HEARTH_UNINSTALL_MODE:-}"
HEARTH_UNINSTALL_YES="${HEARTH_UNINSTALL_YES:-0}"
HEARTH_UNINSTALL_REMOVE_OLLAMA_MODELS="${HEARTH_UNINSTALL_REMOVE_OLLAMA_MODELS:-0}"
HEARTH_UNINSTALL_PLAN_ONLY="${HEARTH_UNINSTALL_PLAN_ONLY:-0}"

hearth_uninstall_note() { printf '    %s\n' "$*"; }
hearth_uninstall_warn() { printf 'warning: %s\n' "$*" >&2; }

hearth_uninstall_resolve_mode() {
  if [[ "${HEARTH_UNINSTALL_PURGE}" == "1" ]]; then
    HEARTH_UNINSTALL_MODE="remove-everything"
  fi
  if [[ -z "${HEARTH_UNINSTALL_MODE}" ]]; then
    return 1
  fi
  case "${HEARTH_UNINSTALL_MODE}" in
    keep-data|remove-everything) return 0 ;;
    *)
      hearth_uninstall_warn "Unknown HEARTH_UNINSTALL_MODE=${HEARTH_UNINSTALL_MODE}"
      return 1
      ;;
  esac
}

hearth_uninstall_interactive_choose_mode() {
  if ! [[ -t 0 ]]; then
    hearth_uninstall_warn "No TTY and no mode set — use --keep-data or --remove-everything (and --yes for scripts)."
    return 1
  fi
  cat <<'EOF'

Hearth uninstall / reset — choose one:

  1) Uninstall, keep my data
     Removes Hearth.app and the LaunchAgents (com.hearth.daemon and com.hearth.nb).
     Keeps memory (hearth.db and data/nb), preferences, logs, .env, venv, venv-nb, and the saved Telegram connection.

  2) Remove everything
     Also removes Application Support, preferences, caches, install receipt, optional dev clone,
     Homebrew/python/ollama the installer added, Telegram secrets, and legacy token files.
     Ollama models are removed only if you agree in a follow-up prompt.

EOF
  local choice=""
  while true; do
    read -r -p "Enter 1 or 2: " choice
    case "${choice}" in
      1) HEARTH_UNINSTALL_MODE="keep-data"; return 0 ;;
      2) HEARTH_UNINSTALL_MODE="remove-everything"; return 0 ;;
      *) printf 'Please enter 1 or 2.\n' ;;
    esac
  done
}

hearth_uninstall_prompt_ollama_models() {
  [[ "${HEARTH_UNINSTALL_MODE}" == "remove-everything" ]] || return 0
  if [[ "${HEARTH_UNINSTALL_REMOVE_OLLAMA_MODELS}" == "1" ]]; then
    return 0
  fi
  if [[ "${MODEL_PULLED_BY_HEARTH:-0}" != "1" || -z "${OLLAMA_MODEL:-}" ]]; then
    hearth_uninstall_note "No receipt-tracked Ollama model to remove."
    return 0
  fi
  if [[ "${HEARTH_UNINSTALL_YES}" == "1" ]]; then
    hearth_uninstall_note "Skipping Ollama model ${OLLAMA_MODEL} (pass --remove-ollama-models to delete)."
    return 0
  fi
  if ! [[ -t 0 ]]; then
    hearth_uninstall_note "Skipping Ollama model ${OLLAMA_MODEL} (non-interactive; use --remove-ollama-models)."
    return 0
  fi
  local ans=""
  read -r -p "Also delete Ollama model ${OLLAMA_MODEL}? [y/N] " ans
  case "${ans}" in
    y|Y|yes|Yes|YES) HEARTH_UNINSTALL_REMOVE_OLLAMA_MODELS=1 ;;
    *) hearth_uninstall_note "Keeping Ollama model ${OLLAMA_MODEL} on disk." ;;
  esac
}

hearth_uninstall_print_plan() {
  local mode="$1"
  printf '\n==> Plan: %s\n' "${mode}"
  if [[ "${mode}" == "keep-data" ]]; then
    printf 'Will remove:\n'
    hearth_uninstall_note "${APP_PATH:-/Applications/Hearth.app}"
    hearth_uninstall_note "${HOME}/Library/LaunchAgents/${LAUNCH_AGENT_LABEL:-com.hearth.daemon}.plist"
    hearth_uninstall_note "${HOME}/Library/LaunchAgents/${NB_LAUNCH_AGENT_LABEL:-com.hearth.nb}.plist"
    printf 'Will keep:\n'
    hearth_uninstall_note "${DEFAULT_APP_SUPPORT:-${HOME}/Library/Application Support/Hearth} (including data/hearth.db, data/nb, secrets, .env, logs, venv, venv-nb)"
    hearth_uninstall_note "${HOME}/Library/Preferences/${APP_BUNDLE_ID:-com.hearth.app}.plist"
    hearth_uninstall_note "${HOME}/Library/Caches/${APP_BUNDLE_ID:-com.hearth.app}"
    hearth_uninstall_note "Dev clone ${CLONE_DIR:-${HOME}/hearth} (if present)"
    hearth_uninstall_note "Ollama and local models"
    return 0
  fi
  printf 'Will remove:\n'
  hearth_uninstall_note "${APP_PATH:-/Applications/Hearth.app}"
  hearth_uninstall_note "${HOME}/Library/LaunchAgents/${LAUNCH_AGENT_LABEL:-com.hearth.daemon}.plist"
  hearth_uninstall_note "${HOME}/Library/LaunchAgents/${NB_LAUNCH_AGENT_LABEL:-com.hearth.nb}.plist"
  hearth_uninstall_note "${DEFAULT_APP_SUPPORT:-${HOME}/Library/Application Support/Hearth} (all data, logs, secrets, venv, venv-nb, data/nb)"
  hearth_uninstall_note "${HOME}/Library/Preferences/${APP_BUNDLE_ID:-com.hearth.app}.plist"
  hearth_uninstall_note "${HOME}/Library/Caches/${APP_BUNDLE_ID:-com.hearth.app}"
  hearth_uninstall_note "${HOME}/Library/Saved Application State/${APP_BUNDLE_ID:-com.hearth.app}.savedState"
  hearth_uninstall_note "Legacy ~/.hearth token file (if any)"
  hearth_uninstall_note "Hearth-related login Keychain items"
  if hearth_uninstall_data_protection_active; then
    hearth_uninstall_note "Data protection Keychain items and ${HEARTH_PROTECTED_SUPPORT}/releases (administrator password may be required)"
  fi
  if [[ "${CLONE_MANAGED:-0}" == "1" ]]; then
    hearth_uninstall_note "Installer clone ${CLONE_DIR:-${HOME}/hearth} (when safe)"
  fi
  if [[ "${OLLAMA_INSTALLED_BY_HEARTH:-0}" == "1" ]]; then
    hearth_uninstall_note "Ollama installed by Hearth (${OLLAMA_METHOD:-unknown})"
  fi
  if [[ "${BREW_PYTHON_INSTALLED:-0}" == "1" ]]; then
    hearth_uninstall_note "Homebrew python@3.13 or python@3.12 (if the installer added it)"
  fi
  if [[ "${MODEL_PULLED_BY_HEARTH:-0}" == "1" && -n "${OLLAMA_MODEL:-}" ]]; then
    if [[ "${HEARTH_UNINSTALL_REMOVE_OLLAMA_MODELS}" == "1" ]]; then
      hearth_uninstall_note "Ollama model ${OLLAMA_MODEL}"
    else
      hearth_uninstall_note "Ollama model ${OLLAMA_MODEL} — kept unless you agree to remove"
    fi
  fi
}

hearth_uninstall_confirm() {
  local mode="$1"
  hearth_uninstall_print_plan "${mode}"
  if [[ "${HEARTH_UNINSTALL_PLAN_ONLY}" == "1" ]]; then
    return 0
  fi
  if [[ "${HEARTH_UNINSTALL_YES}" == "1" ]]; then
    printf '==> Confirmed (--yes)\n'
    return 0
  fi
  if ! [[ -t 0 ]]; then
    hearth_uninstall_warn "Refusing to uninstall without --yes on a non-interactive stream."
    return 1
  fi
  local ans=""
  read -r -p "Proceed? [y/N] " ans
  case "${ans}" in
    y|Y|yes|Yes|YES) return 0 ;;
    *)
      printf 'Aborted.\n'
      return 1
      ;;
  esac
}

_hearth_verify_line() {
  local expected="$1"
  local path="$2"
  if [[ "${expected}" == "gone" ]]; then
    if [[ -e "${path}" ]]; then
      printf 'FAIL  still present: %s\n' "${path}"
      return 1
    fi
    printf 'PASS  removed: %s\n' "${path}"
    return 0
  fi
  if [[ -e "${path}" ]]; then
    printf 'PASS  kept: %s\n' "${path}"
    return 0
  fi
  printf 'FAIL  missing (expected kept): %s\n' "${path}"
  return 1
}

hearth_uninstall_verify_results() {
  local mode="$1"
  local failed=0
  local plist="${HOME}/Library/LaunchAgents/${LAUNCH_AGENT_LABEL:-com.hearth.daemon}.plist"
  local nb_plist="${HOME}/Library/LaunchAgents/${NB_LAUNCH_AGENT_LABEL:-com.hearth.nb}.plist"
  local app_path="${APP_PATH:-/Applications/Hearth.app}"
  local sup="${DEFAULT_APP_SUPPORT:-${HOME}/Library/Application Support/Hearth}"
  local prefs="${HOME}/Library/Preferences/${APP_BUNDLE_ID:-com.hearth.app}.plist"
  local db="${sup}/data/hearth.db"
  local vault="${sup}/secrets/telegram-bot-token"

  printf '\n==> Verification\n'
  _hearth_verify_line gone "${app_path}" || failed=1
  _hearth_verify_line gone "${plist}" || failed=1
  _hearth_verify_line gone "${nb_plist}" || failed=1

  if [[ "${mode}" == "keep-data" ]]; then
    _hearth_verify_line kept "${sup}" || failed=1
    if [[ -f "${db}" ]]; then
      _hearth_verify_line kept "${db}" || failed=1
    else
      hearth_uninstall_note "(no hearth.db yet — OK for fresh install)"
    fi
    local nb_data="${sup}/data/nb"
    if [[ -d "${nb_data}" ]]; then
      _hearth_verify_line kept "${nb_data}" || failed=1
    else
      hearth_uninstall_note "(no data/nb yet — OK for fresh install)"
    fi
    if [[ -d "${sup}/venv-nb" ]]; then
      _hearth_verify_line kept "${sup}/venv-nb" || failed=1
    fi
    if [[ -f "${prefs}" ]]; then
      _hearth_verify_line kept "${prefs}" || failed=1
    else
      hearth_uninstall_note "(no preferences plist yet — OK)"
    fi
    if [[ -f "${vault}" ]]; then
      _hearth_verify_line kept "${vault}" || failed=1
    else
      hearth_uninstall_note "(no Telegram vault file — OK)"
    fi
  else
    _hearth_verify_line gone "${sup}" || failed=1
    _hearth_verify_line gone "${prefs}" || failed=1
    _hearth_verify_line gone "${vault}" || failed=1
    _hearth_verify_line gone "${HEARTH_TOKEN_PRESERVE_PATH:-${HOME}/.hearth/telegram-bot-token}" || failed=1
  fi

  if [[ "${failed}" -ne 0 ]]; then
    hearth_uninstall_warn "One or more verification checks failed."
    return 1
  fi
  printf '==> All verification checks passed.\n'
  return 0
}

hearth_uninstall_data_protection_active() {
  on_macos && { hearth_data_protection_requested || [[ -d "${HEARTH_PROTECTED_SUPPORT}/releases" ]] \
    || [[ "$(hearth_receipt_field protected_runtime)" == "True" ]]; }
}

hearth_uninstall_purge_data_protection() {
  local host="$1"
  safe_removal_path "${host}" || { hearth_uninstall_warn "Refusing unsafe HearthNBHost path: ${host}"; return 1; }
  if [[ ! -e "${host}" ]]; then
    hearth_uninstall_warn "Signed HearthNBHost is absent. Data protection Keychain items could not be purged."
    return 0
  fi
  if [[ ! -f "${host}" || ! -x "${host}" ]] || ! "${host}" keychain purge-data-protection; then
    hearth_uninstall_warn "Data protection Keychain purge failed. A signed HearthNBHost with the Keychain entitlement is required."
    return 1
  fi
}

_hearth_delete_login_keychain_item() {
  local status=0 details
  details="$(security delete-generic-password "$@" 2>&1 >/dev/null)" || status=$?
  [[ "${status}" == "0" || "${status}" == "44" ]] && return 0
  hearth_uninstall_warn "Login Keychain deletion failed (exit ${status}) for $*${details:+ — ${details}}"
  return 1
}

hearth_uninstall_purge_keychain_items() {
  command -v security >/dev/null 2>&1 || return 0
  local label service account failed=0
  local login="${HOME}/Library/Keychains/login.keychain-db"
  [[ -f "${login}" ]] || login="${HOME}/Library/Keychains/login.keychain"
  for label in "Hearth" "com.hearth.app" "com.hearth.daemon"; do
    _hearth_delete_login_keychain_item -l "${label}" "${login}" || failed=1
  done
  # Mirror HEARTH_KEYCHAIN_ITEMS so cleanup also works without an installed runtime.
  while read -r service account; do
    _hearth_delete_login_keychain_item -s "${service}" -a "${account}" "${login}" || failed=1
  done < <(
    printf '%s %s\n' hearth-google-oauth default hearth-google-oauth refresh
    printf 'hearth-google-client %s\n' desktop client-id client-secret
    printf '%s %s\n' hearth-tavily api-key
    printf '%s bot-token\n' hearth_test_davidsods_bot hearth_test_{1..9}_davidsods_bot
    printf 'hearth.telegram-roundtrip %s\n' api_id api_hash session
  )
  return "${failed}"
}
