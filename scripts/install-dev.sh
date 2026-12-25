#!/usr/bin/env bash
# Idempotent Mac setup for non-developer Hearth testing (davidsods/hearth).
# Telegram-only dev test path: iMessage/WhatsApp off; install receipt for uninstall-dev.sh.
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
  if [[ -n "${script_self}" ]] && [[ "${script_self}" == *install-dev.sh ]] && [[ -f "${script_self}" ]]; then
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
if [[ -n "${SCRIPT_DIR:-}" ]] && [[ -f "${SCRIPT_DIR}/lib/hearth-download-defaults.sh" ]]; then
  # shellcheck source=lib/hearth-download-defaults.sh
  source "${SCRIPT_DIR}/lib/hearth-download-defaults.sh"
fi
HEARTH_DOWNLOAD_BASE="${HEARTH_DOWNLOAD_BASE:-${HEARTH_DOWNLOAD_BASE_DEFAULT:-https://github.com/davidsods/hearth/releases/download}}"
HEARTH_INSTALL_MODE="${HEARTH_INSTALL_MODE:-bundled}"
if [[ "${HEARTH_DEVELOPER_INSTALL:-0}" == "1" ]]; then
  HEARTH_INSTALL_MODE="developer"
fi
export HEARTH_INSTALL_MODE
RECEIPT_INSTALL_MODE="${HEARTH_INSTALL_MODE}"

REPO_URL="${HEARTH_REPO_URL:-https://github.com/${REPO_SLUG}.git}"
CLONE_DIR="${HEARTH_REPO_DIR:-${HOME}/hearth}"
APP_INSTALL="${HEARTH_APP_PATH:-/Applications/Hearth.app}"
BUNDLED_DAEMON_ROOT="${APP_INSTALL}/Contents/Resources/hearth-daemon"
BUNDLED_NB_ROOT="${APP_INSTALL}/Contents/Resources/hearth-nb"
# Empty until select_ollama_model_for_this_mac picks one, unless pinned.
OLLAMA_BASE="${HEARTH_OLLAMA_BASE_MODEL:-}"
HEARTH_OLLAMA_SKIP_VARIANT="${HEARTH_OLLAMA_SKIP_VARIANT:-0}"
MODEL="${HEARTH_OLLAMA_MODEL:-}"
HEARTH_OLLAMA_NUM_CTX="${HEARTH_OLLAMA_NUM_CTX:-}"
SKIP_OLLAMA_PULL="${HEARTH_SKIP_OLLAMA_PULL:-0}"
SKIP_RELEASE="${HEARTH_SKIP_RELEASE_DOWNLOAD:-0}"
OPEN_APP="${HEARTH_OPEN_APP:-1}"
APP_BUNDLE_ID="com.hearth.app"

# Track receipt fields
RECEIPT_OLLAMA_PREEXISTING=0
RECEIPT_OLLAMA_INSTALLED_BY_HEARTH=0
RECEIPT_OLLAMA_METHOD=""
RECEIPT_MODEL_PULLED_BY_HEARTH=0
RECEIPT_CLONE_MANAGED=0
RECEIPT_BREW_PYTHON=0
RECEIPT_PYTHON_FOR_VENV=""
RECEIPT_RELEASE_TAG=""
_HEARTH_RELEASE_STALE=0
CLONE_CREATED=0

log() { printf '==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

on_macos() {
  [[ "$(uname -s)" == "Darwin" ]]
}

has_cmd() {
  command -v "$1" >/dev/null 2>&1
}

hearth_brew_install() {
  HOMEBREW_NO_AUTO_UPDATE=1 brew install --formula "$@"
}

require_macos() {
  on_macos || die "This script must run on macOS (Apple Silicon M-series MacBook/Mac)."
}

hearth_preflight_pythonpath() {
  if [[ -n "${SCRIPT_DIR:-}" ]]; then
    local checkout_src
    checkout_src="$(cd "${SCRIPT_DIR}/.." && pwd)/src"
    if [[ -f "${checkout_src}/hearth_daemon/mac_preflight.py" ]]; then
      printf '%s' "${checkout_src}"
      return 0
    fi
    local lib="${SCRIPT_DIR}/lib/hearth-daemon-preflight"
    if [[ -f "${lib}/hearth_daemon/mac_preflight.py" ]]; then
      printf '%s' "${lib}"
      return 0
    fi
  fi
  if [[ -d "${CLONE_DIR}/src/hearth_daemon" ]]; then
    printf '%s' "${CLONE_DIR}/src"
    return 0
  fi
  local pkg
  pkg="${_HEARTH_PIPE_LIB_TMP:-}"
  if [[ -z "${pkg}" ]]; then
    pkg="$(mktemp -d)"
    _HEARTH_PIPE_LIB_TMP="${pkg}"
  fi
  local mod="${pkg}/hearth_daemon"
  mkdir -p "${mod}"
  if [[ ! -f "${mod}/mac_preflight.py" ]]; then
    if [[ "${HEARTH_INSTALL_MODE}" == "bundled" ]]; then
      die "Mac preflight could not find its helper files. Run install-dev.sh from the Hearth release folder (with scripts/lib), not a trimmed copy."
    fi
    hearth_fetch_script_raw "src/hearth_daemon/__init__.py" "${mod}/__init__.py"
    hearth_fetch_script_raw "src/hearth_daemon/mac_preflight.py" "${mod}/mac_preflight.py"
  fi
  printf '%s' "${pkg}"
}

run_mac_preflight() {
  has_cmd python3 || die "python3 is required to check whether this Mac can run Hearth."
  local py pypath report rc
  py="$(command -v python3)"
  pypath="$(hearth_preflight_pythonpath)"
  set +e
  report="$(
    PYTHONPATH="${pypath}" "${py}" -m hearth_daemon.mac_preflight 2>/dev/null
  )"
  rc=$?
  set -e
  if [[ "${rc}" -ne 0 && "${rc}" -ne 1 ]]; then
    die "Mac preflight failed to run. ${report}"
  fi
  printf '%s\n' "${report}" | "${py}" -c '
import json, sys
data = json.load(sys.stdin)
print(data.get("headline", ""))
print()
print(data.get("message", ""))
hint = data.get("fix_hint")
if hint:
    print()
    print(hint)
'
  MODEL="$(printf '%s' "${report}" | "${py}" -c 'import json,sys; print(json.load(sys.stdin)["chosen_model"])')"
  export MODEL
  PREFLIGHT_RAM_GB="$(printf '%s' "${report}" | "${py}" -c 'import json,sys; print(int((json.load(sys.stdin).get("facts") or {}).get("ram_gib") or 0))')"
  PREFLIGHT_FREE_DISK_GB="$(printf '%s' "${report}" | "${py}" -c 'import json,sys; print(int((json.load(sys.stdin).get("facts") or {}).get("free_disk_gib") or 0))')"
  local can
  can="$(printf '%s' "${report}" | "${py}" -c 'import json,sys; print("1" if json.load(sys.stdin).get("can_proceed") else "0")')"
  if [[ "${can}" != "1" ]]; then
    die "Hearth cannot run on this Mac."
  fi
}

# Default assistant model (matches hearth-nb/src/hearth_nb/ollama_defaults.py).
# Qwen 4 at 48 GiB+, Nanbeige otherwise; Llama when storage is too tight.
# Roll back: HEARTH_OLLAMA_MODEL=nanbeige/Nanbeige4.3-3B:q6_k or HEARTH_OLLAMA_BASE_MODEL=...
# Prints: model, download GB, and the preferred model when disk is tight.
HEARTH_DEFAULT_MODEL="qwen4:35b-a3b"
HEARTH_DEFAULT_DOWNLOAD_GB=36
HEARTH_QWEN4_MIN_RAM_GB=48
HEARTH_NANBEIGE_MODEL="nanbeige/Nanbeige4.3-3B:q6_k"
HEARTH_NANBEIGE_DOWNLOAD_GB=4
HEARTH_LLAMA_MODEL="llama3.2"
HEARTH_LLAMA_DOWNLOAD_GB=2

hearth_default_ollama_base_for_mac() {
  local ram_gb="${1:-0}" free_disk_gb="${2:-0}"
  [[ "${ram_gb}" =~ ^[0-9]+$ ]] || ram_gb=0
  [[ "${free_disk_gb}" =~ ^[0-9]+$ ]] || free_disk_gb=0
  local preferred="${HEARTH_NANBEIGE_MODEL}" download_gb="${HEARTH_NANBEIGE_DOWNLOAD_GB}"
  if (( ram_gb >= HEARTH_QWEN4_MIN_RAM_GB )); then
    preferred="${HEARTH_DEFAULT_MODEL}"
    download_gb="${HEARTH_DEFAULT_DOWNLOAD_GB}"
  fi
  if (( free_disk_gb >= download_gb + 1 )); then
    printf '%s\n%s\n' "${preferred}" "${download_gb}"
  elif (( free_disk_gb >= HEARTH_LLAMA_DOWNLOAD_GB + 1 )); then
    printf '%s\n%s\n%s\n' "${HEARTH_LLAMA_MODEL}" "${HEARTH_LLAMA_DOWNLOAD_GB}" "${preferred}"
  else
    # Preflight has already verified there is room for at least the 1B model.
    printf '%s\n%s\n%s\n' "llama3.2:1b" "1.3" "${preferred}"
  fi
}

select_ollama_model_for_this_mac() {
  if [[ -n "${HEARTH_OLLAMA_MODEL:-}" ]]; then
    # Base tag behind a Hearth variant name, as hearth_nb.ollama_defaults does.
    case "${HEARTH_OLLAMA_MODEL}" in
      hearth-qwen4-*) OLLAMA_BASE="qwen4:${HEARTH_OLLAMA_MODEL#hearth-qwen4-}" ;;
      hearth-gpt-oss-*) OLLAMA_BASE="gpt-oss:${HEARTH_OLLAMA_MODEL#hearth-gpt-oss-}" ;;
      hearth-nanbeige-*-q6_k)
        OLLAMA_BASE="nanbeige/${HEARTH_OLLAMA_MODEL#hearth-nanbeige-}"
        OLLAMA_BASE="${OLLAMA_BASE%-q6_k}:q6_k"
        ;;
      hearth-*-1b) OLLAMA_BASE="${HEARTH_OLLAMA_MODEL#hearth-}"; OLLAMA_BASE="${OLLAMA_BASE%-1b}:1b" ;;
      hearth-*) OLLAMA_BASE="${HEARTH_OLLAMA_MODEL#hearth-}" ;;
      *) OLLAMA_BASE="${HEARTH_OLLAMA_MODEL}" ;;
    esac
    MODEL="${HEARTH_OLLAMA_MODEL}"
    log "Assistant model: ${MODEL} (set by HEARTH_OLLAMA_MODEL)"
    return 0
  fi
  if [[ -n "${OLLAMA_BASE}" ]]; then
    MODEL="${OLLAMA_BASE}"
    log "Assistant model: ${MODEL} (set by HEARTH_OLLAMA_BASE_MODEL)"
    return 0
  fi
  if [[ "${MODEL:-}" == *":1b" ]]; then
    # Preflight picked the smallest model because memory or storage is very tight.
    OLLAMA_BASE="${MODEL}"
    return 0
  fi
  local out model size disk_limited_model ram="${PREFLIGHT_RAM_GB:-0}"
  out="$(hearth_default_ollama_base_for_mac "${ram}" "${PREFLIGHT_FREE_DISK_GB:-0}")"
  model="$(printf '%s\n' "${out}" | sed -n '1p')"
  size="$(printf '%s\n' "${out}" | sed -n '2p')"
  disk_limited_model="$(printf '%s\n' "${out}" | sed -n '3p')"
  OLLAMA_BASE="${model}"
  MODEL="${model}"
  export MODEL
  if [[ -n "${disk_limited_model}" ]]; then
    warn "Storage is tight on this Mac. Free up space and run setup again to switch to ${disk_limited_model}."
  fi
  log "Assistant model: ${model} (about ${size} GB download). This Mac has ${ram} GB of memory."
}

python_version_triple() {
  local py="$1"
  "${py}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")'
}

python_supports_hearth_venv() {
  local py="$1"
  local tmp
  tmp="$(mktemp -d)"
  trap 'rm -rf "${tmp}"; trap - RETURN' RETURN
  if ! "${py}" -m venv "${tmp}/v" >/dev/null 2>&1; then
    return 1
  fi
  if ! "${tmp}/v/bin/pip" install -q "pydantic-ai==2.77.0" >/dev/null 2>&1; then
    return 1
  fi
  return 0
}

select_python_for_nb_venv() {
  # hearth-nb developer bootstrap uses .python-for-venv pinned to Python 3.13.
  local candidates=()
  local brew_py=""
  if has_cmd python3.13; then
    candidates+=("$(command -v python3.13)")
  fi
  if has_cmd brew; then
    brew_py="$(brew --prefix python@3.13 2>/dev/null)/bin/python3.13"
    if [[ -x "${brew_py}" ]]; then
      candidates+=("${brew_py}")
    fi
    brew_py="$(brew --prefix python@3.13 2>/dev/null)/bin/python3"
    if [[ -x "${brew_py}" ]]; then
      candidates+=("${brew_py}")
    fi
  fi
  local py ver
  if [[ ${#candidates[@]} -gt 0 ]]; then
    for py in $(printf '%s\n' "${candidates[@]}" | awk '!seen[$0]++'); do
      [[ -x "${py}" ]] || continue
      ver="$(python_version_triple "${py}")"
      case "${ver}" in
        3.13.*) ;;
        *)
          warn "Skipping ${py} (${ver}); .python-for-venv is pinned to Python 3.13"
          continue
          ;;
      esac
      log "Checking Python ${ver} for .python-for-venv (${py})"
      if python_supports_hearth_venv "${py}"; then
        RECEIPT_PYTHON_FOR_VENV="${py}"
        log "Using Python ${ver} for .python-for-venv"
        return 0
      fi
      warn "Python ${ver} failed venv/pydantic-ai smoke test"
    done
  fi

  if has_cmd brew; then
    log "Installing python@3.13 via Homebrew (.python-for-venv pin)"
    hearth_brew_install python@3.13
    RECEIPT_BREW_PYTHON=1
    brew_py="$(brew --prefix python@3.13)/bin/python3.13"
    if [[ ! -x "${brew_py}" ]]; then
      brew_py="$(brew --prefix python@3.13)/bin/python3"
    fi
    if python_supports_hearth_venv "${brew_py}"; then
      RECEIPT_PYTHON_FOR_VENV="${brew_py}"
      return 0
    fi
  fi
  die "Python 3.13 is required for hearth-nb (.python-for-venv pin). Install: brew install python@3.13"
}

python_triple_supported_for_legacy() {
  local ver="$1"
  case "${ver}" in
    3.11.*|3.12.*|3.13.*|3.14.*) return 0 ;;
    *) return 1 ;;
  esac
}

select_python_for_legacy_venv() {
  local candidates=()
  local hint="${HOME}/Library/Application Support/Hearth/.python-for-venv"
  local py ver
  if [[ -f "${hint}" ]]; then
    candidates+=("$(tr -d '[:space:]' < "${hint}")")
  fi
  for minor in 12 11 13 14; do
    if has_cmd "python3.${minor}"; then
      candidates+=("$(command -v "python3.${minor}")")
    fi
  done
  if has_cmd python3; then
    candidates+=("$(command -v python3)")
  fi
  for py in $(printf '%s\n' "${candidates[@]}" | awk '!seen[$0]++'); do
    [[ -x "${py}" ]] || continue
    ver="$(python_version_triple "${py}")"
    if ! python_triple_supported_for_legacy "${ver}"; then
      continue
    fi
    log "Checking Python ${ver} for legacy .python-for-venv (${py})"
    if python_supports_hearth_venv "${py}"; then
      RECEIPT_PYTHON_FOR_VENV="${py}"
      log "Using Python ${ver} for legacy .python-for-venv"
      return 0
    fi
    warn "Python ${ver} failed venv/pydantic-ai smoke test"
  done
  die "Python >=3.11,<3.15 with pydantic-ai support is required for the legacy daemon venv"
}

bootstrap_nb_venv_if_selected() {
  if [[ -n "${DAEMON_MODE:-}" ]]; then [[ "${DAEMON_MODE}" == "nb" ]] || return 0; else nb_engine_explicitly_selected || return 0; fi
  local sup="${HOME}/Library/Application Support/Hearth"
  local venv="${sup}/venv-nb"
  local helper=""
  # Keep main's behavior for an existing venv-nb (no re-bootstrap); only drop the stale module.
  if [[ -x "${venv}/bin/python" ]]; then
    [[ ! -L "${venv}" ]] || die "refusing symlinked venv-nb at ${venv}"
    for helper in "${BUNDLED_NB_ROOT:-}/scripts/lib/hearth-nb-python.sh"       "${CLONE_DIR:-}/scripts/lib/hearth-nb-python.sh" "${SCRIPT_DIR:-/nonexistent}/lib/hearth-nb-python.sh"; do
      if [[ -f "${helper}" ]]; then
        # shellcheck source=/dev/null
        source "${helper}"
        if declare -F hearth_nb_remove_stale_action_fixture >/dev/null 2>&1; then
          hearth_nb_remove_stale_action_fixture "${venv}" || return $?
          break
        fi
      fi
    done
    return 0
  fi
  if [[ -f "${BUNDLED_NB_ROOT}/scripts/hearth-nb-bootstrap-bundled.sh" ]]; then
    log "Bootstrapping hearth-nb venv-nb (hearthEngine=nb)"
    bash "${BUNDLED_NB_ROOT}/scripts/hearth-nb-bootstrap-bundled.sh" "${BUNDLED_NB_ROOT}" "${sup}"
    return 0
  fi
  if [[ -f "${CLONE_DIR}/scripts/hearth-nb-bootstrap.sh" ]]; then
    log "Bootstrapping hearth-nb venv-nb from ${CLONE_DIR}"
    bash "${CLONE_DIR}/scripts/hearth-nb-bootstrap.sh" "${CLONE_DIR}" "${sup}"
    return 0
  fi
  die "hearthEngine=nb is set but hearth-nb bootstrap scripts are missing"
}

install_hearth_nb_dev_editable() {
  [[ "${HEARTH_INSTALL_MODE}" == "developer" ]] || return 0
  local dev_pkg="${CLONE_DIR}/hearth-nb-dev"
  [[ -f "${dev_pkg}/pyproject.toml" ]] || return 0
  local sup="${HOME}/Library/Application Support/Hearth"
  local pip
  for pip in "${sup}/venv-nb/bin/pip" "${sup}/venv/bin/pip"; do
    if [[ -x "${pip}" ]]; then
      log "Installing hearth-nb-dev (editable, no deps) into $(dirname "$(dirname "${pip}")")"
      "${pip}" install --no-deps -e "${dev_pkg}"
    fi
  done
}

write_install_receipt() {
  local json
  json="$(python3 -c '
import json, os
from datetime import datetime, timezone
print(json.dumps({
    "receipt_version": 1,
    "install_mode": os.environ.get("RECEIPT_INSTALL_MODE", "bundled"),
    "protected_runtime": os.environ["RECEIPT_DAEMON_MODE"] == "nb-protected",
    "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "repo_slug": os.environ["REPO_SLUG"],
    "app_path": os.environ["APP_INSTALL"],
    "clone_dir": os.environ["CLONE_DIR"],
    "clone_managed_by_hearth": os.environ["RECEIPT_CLONE_MANAGED"] == "1",
    "clone_created_this_run": os.environ["CLONE_CREATED"] == "1",
    "ollama_preexisting": os.environ["RECEIPT_OLLAMA_PREEXISTING"] == "1",
    "ollama_installed_by_hearth": os.environ["RECEIPT_OLLAMA_INSTALLED_BY_HEARTH"] == "1",
    "ollama_install_method": os.environ["RECEIPT_OLLAMA_METHOD"],
    "ollama_model_pulled": (os.environ.get("MODEL") or os.environ.get("OLLAMA_BASE", "")) if os.environ["RECEIPT_MODEL_PULLED_BY_HEARTH"] == "1" else "",
    "ollama_model_pulled_by_hearth": os.environ["RECEIPT_MODEL_PULLED_BY_HEARTH"] == "1",
    "python_for_venv": os.environ["RECEIPT_PYTHON_FOR_VENV"],
    "brew_python_installed_by_hearth": os.environ["RECEIPT_BREW_PYTHON"] == "1",
    "release_tag": os.environ["RECEIPT_RELEASE_TAG"],
    "channels": "telegram-only",
    "model_name": os.environ.get("MODEL") or os.environ.get("OLLAMA_BASE", "llama3.2"),
    "ollama_base_model": os.environ.get("OLLAMA_BASE", ""),
    "ollama_num_ctx": int(os.environ["HEARTH_OLLAMA_NUM_CTX"]) if os.environ.get("HEARTH_OLLAMA_NUM_CTX", "").isdigit() else 0,
}))
' )"
  hearth_write_receipt "${json}"
  log "Wrote install receipt to $(hearth_receipt_path)"
}

export_receipt_env() {
  export REPO_SLUG APP_INSTALL BUNDLED_DAEMON_ROOT CLONE_DIR MODEL OLLAMA_BASE HEARTH_OLLAMA_NUM_CTX
  export RECEIPT_CLONE_MANAGED CLONE_CREATED
  export RECEIPT_OLLAMA_PREEXISTING RECEIPT_OLLAMA_INSTALLED_BY_HEARTH RECEIPT_OLLAMA_METHOD
  export RECEIPT_MODEL_PULLED_BY_HEARTH RECEIPT_BREW_PYTHON RECEIPT_PYTHON_FOR_VENV RECEIPT_RELEASE_TAG
  export RECEIPT_INSTALL_MODE
}

sync_install_receipt() {
  local -x RECEIPT_DAEMON_MODE="${1:-}"
  export_receipt_env
  write_install_receipt
}

configure_dev_test_app_defaults() {
  if ! has_cmd defaults; then
    return 0
  fi
  log "Configuring Hearth dev-test onboarding (Telegram only, skip iMessage)"
  defaults delete "${APP_BUNDLE_ID}" hearth.onboarding.completed 2>/dev/null || true
  defaults delete "${APP_BUNDLE_ID}" hearth.preservedTelegramToken 2>/dev/null || true
  defaults write "${APP_BUNDLE_ID}" hearth.devTestInstall -bool true
  defaults write "${APP_BUNDLE_ID}" hearth.onboarding.completed -bool false
}

ensure_telegram_token_preserved() {
  hearth_telegram_migrate_and_restore
  log "$(hearth_telegram_install_status)"
}

check_xcode_cli() {
  if ! xcode-select -p >/dev/null 2>&1; then
    warn "Xcode Command Line Tools not detected (needed for git clone). Run: xcode-select --install"
  fi
}

gh_authenticated() {
  has_cmd gh && gh auth status >/dev/null 2>&1
}

missing_github_auth_die() {
  die "Cannot download Hearth.app as a developer without GitHub auth for ${REPO_SLUG}.
Install and log in:  brew install gh && gh auth login
Or set GITHUB_TOKEN with repo read access, then re-run.
Developer path only — default install uses HEARTH_DOWNLOAD_BASE (no gh)."
}

bundled_download_failed_die() {
  die "Could not download Hearth.app from the configured release archive.
Adjust HEARTH_DOWNLOAD_BASE or HEARTH_RELEASE_TAG if your host moved the build.
Ask whoever invited you for the install link if the download keeps failing."
}

install_ollama() {
  if has_cmd ollama; then
    log "Ollama already installed ($(command -v ollama))"
    RECEIPT_OLLAMA_PREEXISTING=1
    return 0
  fi
  if has_cmd brew; then
    log "Installing Ollama via Homebrew"
    hearth_brew_install ollama
    RECEIPT_OLLAMA_INSTALLED_BY_HEARTH=1
    RECEIPT_OLLAMA_METHOD="brew"
    return 0
  fi
  if [[ "${HEARTH_INSTALL_MODE}" == "developer" ]]; then
    log "Homebrew not found (optional for developer installs)"
    cat <<'EOF' >&2
  Optional — install Homebrew for Ollama or GitHub CLI (developer path only):
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
EOF
  fi
  log "Installing Ollama via official installer (no Homebrew required)"
  local tmp
  tmp="$(mktemp -d)"
  trap 'rm -rf "${tmp}"; trap - RETURN' RETURN
  curl -fsSL -o "${tmp}/Ollama.dmg" "https://ollama.com/download/Ollama.dmg"
  hdiutil attach "${tmp}/Ollama.dmg" -nobrowse -quiet
  cp -R "/Volumes/Ollama/Ollama.app" /Applications/ 2>/dev/null || cp -R "/Volumes/Ollama 1/Ollama.app" /Applications/ 2>/dev/null || \
    die "Could not find Ollama.app in the mounted DMG"
  hdiutil detach "$(hdiutil info | grep -m1 '/Volumes/Ollama' | awk '{print $1}')" -quiet 2>/dev/null || true
  RECEIPT_OLLAMA_INSTALLED_BY_HEARTH=1
  RECEIPT_OLLAMA_METHOD="dmg"
  log "Open Ollama from Applications once if the menu bar icon does not appear."
}

ollama_api_ready() {
  curl -fsS "http://127.0.0.1:11434/api/version" >/dev/null 2>&1
}

require_qwen4_ollama_version() {
  local name
  read -r name <<< "${OLLAMA_BASE}"
  name="$(printf '%s' "${name##*/}" | tr '[:upper:]' '[:lower:]')"
  # Match the model component just as hearth_nb.ollama_defaults.is_qwen4_model does.
  case "${name%%:*}" in
    qwen4|hearth-qwen4|hearth-qwen4-*) ;;
    *) return 0 ;;
  esac
  if ! curl -fsS --max-time 5 "http://127.0.0.1:11434/api/version" | python3 -c '
import json, re, sys
version = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(-[\w.-]+)?(?:\+[\w.-]+)?", json.load(sys.stdin)["version"])
if not version:
    sys.exit(1)
release = tuple(map(int, version.groups()[:3]))
minimum = (0, 40, 22)
sys.exit(0 if release > minimum or (release == minimum and not version[4]) else 1)
' 2>/dev/null; then
    die "Qwen 4 requires Ollama 0.40.22 or newer. Update Ollama and run setup again."
  fi
}

ensure_ollama_running() {
  if ollama_api_ready; then
    log "Ollama API is reachable"
    return 0
  fi
  if [[ -d /Applications/Ollama.app ]]; then
    log "Starting Ollama.app"
    open -a Ollama 2>/dev/null || true
  elif has_cmd brew && brew list --formula ollama >/dev/null 2>&1; then
    log "Starting Ollama via brew services (Homebrew formula — no Ollama.app)"
    HOMEBREW_NO_AUTO_UPDATE=1 brew services start ollama 2>/dev/null || true
  elif has_cmd ollama; then
    log "Starting ollama serve"
    if ! pgrep -x ollama >/dev/null 2>&1; then
      nohup ollama serve >"${TMPDIR:-/tmp}/hearth-ollama-serve.log" 2>&1 &
    fi
  fi
  local attempt=0
  local max_attempts=30
  while [[ "${attempt}" -lt "${max_attempts}" ]]; do
    if ollama_api_ready; then
      log "Ollama API is reachable"
      return 0
    fi
    sleep 2
    attempt=$((attempt + 1))
  done
  die "Ollama API not responding (~60s). Homebrew: brew services start ollama — or run: ollama serve"
}

pull_base_model() {
  [[ "${SKIP_OLLAMA_PULL}" == "1" ]] && { log "Skipping model pull (HEARTH_SKIP_OLLAMA_PULL=1)"; return 0; }
  has_cmd ollama || die "ollama CLI missing after install"
  ensure_ollama_running
  local base="${OLLAMA_BASE}"
  if [[ "${HEARTH_OLLAMA_SKIP_VARIANT}" == "1" ]]; then
    base="${MODEL:-${OLLAMA_BASE}}"
  fi
  if ollama list 2>/dev/null | awk '{print $1}' | grep -qx "${base}"; then
    log "Ollama base model ${base} already present"
    return 0
  fi
  log "Pulling Ollama base model: ${base}"
  ollama pull "${base}"
  RECEIPT_MODEL_PULLED_BY_HEARTH=1
}

hearth_ollama_context_py() {
  local py="${RECEIPT_PYTHON_FOR_VENV:-python3}"
  if [[ -d "${CLONE_DIR}/src/hearth_daemon" ]]; then
    PYTHONPATH="${CLONE_DIR}/src" "${py}" -m hearth_daemon.ollama_context "$@"
    return
  fi
  local pkg mod
  pkg="$(mktemp -d)"
  mod="${pkg}/hearth_daemon"
  mkdir -p "${mod}"
  hearth_fetch_script_raw "src/hearth_daemon/__init__.py" "${mod}/__init__.py"
  hearth_fetch_script_raw "src/hearth_daemon/ollama_context.py" "${mod}/ollama_context.py"
  PYTHONPATH="${pkg}" "${py}" -m hearth_daemon.ollama_context "$@"
}

hearth_patch_ollama_env() {
  local env_file="${HOME}/Library/Application Support/Hearth/.env"
  mkdir -p "$(dirname "${env_file}")"
  touch "${env_file}"
  python3 - "${env_file}" "${MODEL}" "${HEARTH_OLLAMA_NUM_CTX}" <<'PY'
import fcntl, pathlib, re, sys
_env_lock = open(sys.argv[1] + ".lock", "a"); fcntl.flock(_env_lock, fcntl.LOCK_EX)
path, model, num_ctx = sys.argv[1:4]
text = pathlib.Path(path).read_text(encoding="utf-8") if pathlib.Path(path).exists() else ""
lines = text.splitlines()
out: list[str] = []
seen_model = seen_ctx = False
for line in lines:
    if line.startswith("HEARTH_OLLAMA_MODEL="):
        out.append(f"HEARTH_OLLAMA_MODEL={model}")
        seen_model = True
    elif line.startswith("HEARTH_OLLAMA_NUM_CTX="):
        out.append(f"HEARTH_OLLAMA_NUM_CTX={num_ctx}")
        seen_ctx = True
    else:
        out.append(line)
if not seen_model:
    out.append(f"HEARTH_OLLAMA_MODEL={model}")
if not seen_ctx:
    out.append(f"HEARTH_OLLAMA_NUM_CTX={num_ctx}")
pathlib.Path(path).write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
PY
}

ensure_hearth_ollama_variant() {
  [[ "${SKIP_OLLAMA_PULL}" == "1" ]] && {
    MODEL="${MODEL:-${OLLAMA_BASE}}"
    HEARTH_OLLAMA_NUM_CTX="${HEARTH_OLLAMA_NUM_CTX:-4096}"
    return 0
  }
  has_cmd ollama || return 0
  ensure_ollama_running
  export HEARTH_OLLAMA_BASE_MODEL="${OLLAMA_BASE}"
  export HEARTH_OLLAMA_SKIP_VARIANT
  if [[ -n "${HEARTH_OLLAMA_MODEL:-}" ]]; then
    export HEARTH_OLLAMA_MODEL
  else
    unset HEARTH_OLLAMA_MODEL || true
  fi
  local mem_gb
  mem_gb="$(sysctl -n hw.memsize 2>/dev/null | awk '{print int($1/1024/1024/1024)}' || echo 0)"
  export HEARTH_INSTALL_RAM_GB="${mem_gb}"
  local out rebuilt skip_variant="${HEARTH_OLLAMA_SKIP_VARIANT}"
  if [[ "${HEARTH_OLLAMA_MODEL:-}" == "${OLLAMA_BASE}" ]] ||
    [[ "${OLLAMA_BASE}" == "${HEARTH_DEFAULT_MODEL}" && -z "${HEARTH_OLLAMA_MODEL:-}" ]]; then
    skip_variant=1
  fi
  out="$(HEARTH_OLLAMA_SKIP_VARIANT="${skip_variant}" hearth_ollama_context_py ensure)" || die "Ollama context variant setup failed"
  MODEL="$(printf '%s\n' "${out}" | sed -n '1p')"
  HEARTH_OLLAMA_NUM_CTX="$(printf '%s\n' "${out}" | sed -n '2p')"
  rebuilt="$(printf '%s\n' "${out}" | sed -n '3p')"
  if [[ "${rebuilt}" == "1" ]]; then
    log "Created/updated Ollama model ${MODEL} (num_ctx=${HEARTH_OLLAMA_NUM_CTX})"
    RECEIPT_MODEL_PULLED_BY_HEARTH=1
  else
    log "Ollama model ${MODEL} already matches tier (num_ctx=${HEARTH_OLLAMA_NUM_CTX})"
  fi
  hearth_patch_ollama_env
}

marker_clone_managed() {
  mkdir -p "${CLONE_DIR}"
  date -u +"%Y-%m-%dT%H:%M:%SZ" > "${CLONE_DIR}/${HEARTH_INSTALLER_MARKER}"
  RECEIPT_CLONE_MANAGED=1
}

clone_repo() {
  if [[ -d "${CLONE_DIR}/src/hearth_daemon" ]]; then
    log "Hearth sources already at ${CLONE_DIR}"
    if [[ -f "${CLONE_DIR}/${HEARTH_INSTALLER_MARKER}" ]]; then
      RECEIPT_CLONE_MANAGED=1
    else
      warn "Existing clone without installer marker — uninstall will not remove this directory automatically."
    fi
    return 0
  fi
  if gh_authenticated; then
    log "Cloning ${REPO_SLUG} to ${CLONE_DIR} (gh)"
  else
    has_cmd git || die "git not found; install Xcode Command Line Tools (xcode-select --install)"
    log "Cloning ${REPO_SLUG} to ${CLONE_DIR}"
  fi
  if gh_authenticated; then
    gh repo clone "${REPO_SLUG}" "${CLONE_DIR}" -- --depth 1
  elif git clone --depth 1 "${REPO_URL}" "${CLONE_DIR}" 2>/dev/null; then
    :
  else
    missing_github_auth_die
  fi
  CLONE_CREATED=1
  marker_clone_managed
}

release_zip_asset_url_from_json() {
  python3 -c '
import json, sys
data = json.load(sys.stdin)
for a in data.get("assets", []):
    n = a.get("name", "")
    if n.startswith("Hearth-") and n.endswith(".zip"):
        print(a["url"])
        sys.exit(0)
sys.exit(1)
'
}

release_tag_from_json() {
  python3 -c 'import json,sys; print(json.load(sys.stdin).get("tag_name",""))'
}

latest_release_zip_via_api() {
  [[ -n "${GITHUB_TOKEN:-}" ]] || return 1
  local api="https://api.github.com/repos/${REPO_SLUG}/releases/latest"
  local json asset_api
  json="$(curl -fsSL \
    -H "Accept: application/vnd.github+json" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    "${api}")" || return 1
  RECEIPT_RELEASE_TAG="$(printf '%s' "${json}" | release_tag_from_json)" || true
  printf '%s' "${json}" | python3 -c 'import json,sys;d=json.load(sys.stdin);print("==> GitHub /releases/latest tag=%s draft=%s prerelease=%s published_at=%s"%(d.get("tag_name"),d.get("draft"),d.get("prerelease"),d.get("published_at")))' \
    || true
  asset_api="$(printf '%s' "${json}" | release_zip_asset_url_from_json)" || return 1
  printf '%s' "${asset_api}"
}

hearth_log_release_metadata() {
  local tag="${1:-}"
  [[ -n "${tag}" ]] || return 0
  if has_cmd gh; then
    gh release view "${tag}" --repo "${REPO_SLUG}" \
      --json tagName,targetCommitish,createdAt,publishedAt,isDraft,isPrerelease 2>/dev/null \
      | python3 -c 'import json,sys;d=json.load(sys.stdin);print("==> release tag=%s target=%s draft=%s prerelease=%s"%(d.get("tagName"),d.get("targetCommitish"),d.get("isDraft"),d.get("isPrerelease")));print("==> released_at=%s"%(d.get("publishedAt") or d.get("createdAt")))' \
      || true
  fi
}

download_release_zip_public() {
  local dest_dir="$1"
  local zip url
  if declare -F hearth_release_asset_url >/dev/null 2>&1; then
    url="$(hearth_release_asset_url)"
  else
    url="$(hearth_release_asset_url_from_defaults)"
  fi
  zip="${dest_dir}/Hearth-release.zip"
  log "Downloading Hearth.app from release archive (no GitHub login)"
  if curl -fsSL -o "${zip}" "${url}"; then
    RECEIPT_RELEASE_TAG="${HEARTH_RELEASE_TAG:-${HEARTH_DEFAULT_RELEASE_TAG}}"
    return 0
  fi
  return 1
}

download_release_zip_gh() {
  local dest_dir="$1"
  local tag_args=()
  if [[ -n "${HEARTH_RELEASE_TAG:-}" ]]; then
    log "Downloading GitHub release ${HEARTH_RELEASE_TAG} (HEARTH_RELEASE_TAG set)"
    tag_args=(--tag "${HEARTH_RELEASE_TAG}")
  else
    log "Downloading latest published GitHub release (gh: non-draft, non-prerelease)"
  fi
  gh release download --repo "${REPO_SLUG}" "${tag_args[@]}" --pattern 'Hearth-*.zip' \
    --dir "${dest_dir}" --clobber
  local viewed_tag=""
  if [[ -n "${HEARTH_RELEASE_TAG:-}" ]]; then
    viewed_tag="${HEARTH_RELEASE_TAG}"
  else
    viewed_tag="$(gh release view --repo "${REPO_SLUG}" --json tagName -q .tagName 2>/dev/null)" || true
  fi
  if [[ -n "${viewed_tag}" ]]; then
    RECEIPT_RELEASE_TAG="${viewed_tag}"
    hearth_log_release_metadata "${RECEIPT_RELEASE_TAG}"
  fi
}

install_hearth_app_from_zip() {
  local zip="$1"
  local tmp staging app
  tmp="$(dirname "${zip}")"
  staging="${tmp}/staged"
  mkdir -p "${staging}"
  ditto -x -k "${zip}" "${staging}"
  app="${staging}/Hearth.app"
  [[ -d "${app}" ]] || die "Hearth.app not found inside release zip"

  quit_hearth_app_before_replace

  if [[ -e "${APP_INSTALL}" || -L "${APP_INSTALL}" ]]; then
    local target="${APP_INSTALL}"
    [[ "${target}" == /* ]] || target="$(pwd -P)/${target#./}"
    hearth_app_path_is_safe "${target}" "${APP_BUNDLE_ID}" || die "Refusing to replace an unsafe or unrecognized Hearth app path: ${APP_INSTALL}"
    log "Replacing existing ${APP_INSTALL}"
    rm -rf "${APP_INSTALL}"
  fi
  log "Installing to ${APP_INSTALL}"
  ditto "${app}" "${APP_INSTALL}"
  xattr -cr "${APP_INSTALL}" 2>/dev/null || true
}

install_hearth_app() {
  [[ "${SKIP_RELEASE}" == "1" ]] && { log "Skipping Hearth.app download (HEARTH_SKIP_RELEASE_DOWNLOAD=1)"; return 0; }

  local tmp zip="" downloaded=0
  tmp="$(mktemp -d)"
  trap 'rm -rf "${tmp}"; trap - RETURN' RETURN

  if download_release_zip_public "${tmp}"; then
    zip="${tmp}/Hearth-release.zip"
    [[ -f "${zip}" ]] && downloaded=1
  fi

  if [[ "${downloaded}" != "1" && "${HEARTH_INSTALL_MODE}" == "developer" ]] && gh_authenticated; then
    log "Downloading latest release via gh (${REPO_SLUG})"
    if download_release_zip_gh "${tmp}"; then
      zip="$(find "${tmp}" -maxdepth 1 -name 'Hearth-*.zip' -print -quit)"
      [[ -n "${zip}" ]] && downloaded=1
    fi
  fi

  if [[ "${downloaded}" != "1" && "${HEARTH_INSTALL_MODE}" == "developer" && -n "${GITHUB_TOKEN:-}" ]]; then
    local asset_api
    asset_api="$(latest_release_zip_via_api)" || true
    if [[ -n "${asset_api:-}" ]]; then
      zip="${tmp}/Hearth.zip"
      log "Downloading release asset via GitHub API (GITHUB_TOKEN)"
      curl -fsSL \
        -H "Accept: application/octet-stream" \
        -H "Authorization: Bearer ${GITHUB_TOKEN}" \
        -o "${zip}" \
        "${asset_api}"
      downloaded=1
    fi
  fi

  if [[ "${downloaded}" != "1" ]]; then
    if [[ "${HEARTH_INSTALL_MODE}" == "bundled" ]]; then
      bundled_download_failed_die
    fi
    missing_github_auth_die
  fi

  if [[ -n "${RECEIPT_RELEASE_TAG:-}" && "${HEARTH_INSTALL_MODE}" == "developer" && -d "${CLONE_DIR}/.git" ]]; then
    hearth_warn_if_release_app_behind_main "${RECEIPT_RELEASE_TAG}" "${CLONE_DIR}" "${REPO_SLUG}"
  fi

  install_hearth_app_from_zip "${zip}"
}

# hearthEngine=nb and hearthNbCutoverEnabled both have to be set. A missing key stays off.
nb_engine_explicitly_selected() {
  local engine="" cutover=""
  if ! has_cmd defaults; then
    return 1
  fi
  engine="$(defaults read "${APP_BUNDLE_ID}" hearthEngine 2>/dev/null || true)"
  cutover="$(defaults read "${APP_BUNDLE_ID}" hearthNbCutoverEnabled 2>/dev/null || true)"
  [[ "${engine}" == "nb" ]] || return 1
  case "${cutover}" in
    1|true|TRUE|yes|YES) return 0 ;;
    *) return 1 ;;
  esac
}

resolve_daemon_mode() {
  DAEMON_MODE=legacy
  if nb_engine_explicitly_selected; then
    DAEMON_MODE=nb
    hearth_data_protection_requested && DAEMON_MODE=nb-protected
  fi
  export DAEMON_MODE
}

install_protected_runtime_if_enabled() (
  [[ "${DAEMON_MODE}" == "nb-protected" ]] || return 0
  local host="${APP_INSTALL}/Contents/Helpers/HearthNBHost.app/Contents/MacOS/HearthNBHost"
  local bootstrap="${BUNDLED_NB_ROOT}/scripts/hearth-nb-bootstrap-bundled.sh"
  [[ -x "${host}" && -f "${bootstrap}" ]] || die "Protected runtime requires a bundled Hearth.app with HearthNBHost"
  local staged release runtime path owner permissions tmp
  staged="$(bash "${bootstrap}" "${BUNDLED_NB_ROOT}" "${HOME}/Library/Application Support/Hearth" "${APP_INSTALL}/Contents/Info.plist")"
  release="${staged##*/}"
  [[ -n "${release}" && "${release}" != "." && "${release}" != ".." ]] || die "Invalid protected release directory"
  HEARTH_RELEASE_ID="${release}" "${host}" "${staged}" --check
  runtime="${HEARTH_PROTECTED_SUPPORT}/releases/${release}"
  for path in "${HEARTH_PROTECTED_SUPPORT%/*}" "${HEARTH_PROTECTED_SUPPORT}" "${runtime%/*}" "${runtime}"; do
    [[ ! -L "${path}" ]] || die "Refusing symlinked protected runtime path ${path}"
    [[ -e "${path}" ]] || continue
    [[ -d "${path}" ]] || die "Expected a directory at ${path}"
    read -r owner permissions <<< "$(stat -f '%u %Lp' "${path}")"
    [[ "${owner}" == "0" && $((8#${permissions} & 022)) == 0 ]] || die "Expected a root-owned, protected directory at ${path}"
  done
  tmp="$(mktemp -d)"
  trap 'rm -rf "${tmp}"' EXIT
  python3 - "${staged}/release.json" "${runtime}" >"${tmp}/release.json" <<'PY'
import json, sys
from pathlib import Path
stamp = json.loads(Path(sys.argv[1]).read_text())
stamp["runtime_dir"] = sys.argv[2]
print(json.dumps(stamp))
PY
  local -a install=(/usr/bin/install)
  [[ "${EUID}" == "0" ]] || install=(sudo "${install[@]}")
  log "Installing protected hearth-nb runtime at ${runtime}"
  "${install[@]}" -d -o root -g wheel -m 0755 "${runtime}"
  # Open the staged stamp as the invoking user before crossing the privilege boundary.
  "${install[@]}" -S -o root -g wheel -m 0644 /dev/fd/0 "${runtime}/release.json" < "${tmp}/release.json"
  HEARTH_RELEASE_ID="${release}" "${host}" "${runtime}" --check
)

write_python_hint_for_bootstrap() {
  mkdir -p "${HOME}/Library/Application Support/Hearth"
  if [[ -n "${RECEIPT_PYTHON_FOR_VENV}" ]]; then
    printf '%s\n' "${RECEIPT_PYTHON_FOR_VENV}" > "${HOME}/Library/Application Support/Hearth/.python-for-venv"
  fi
}

sync_launch_agent_if_ready() {
  local sup="${HOME}/Library/Application Support/Hearth"
  local nb_py="${sup}/venv-nb/bin/python"
  local legacy_py="${sup}/venv/bin/python"
  local sync_legacy="${CLONE_DIR}/scripts/hearth-sync-launch-agent.sh"
  local sync_nb="${BUNDLED_NB_ROOT}/scripts/hearth-sync-nb-launch-agent.sh"
  if [[ "${DAEMON_MODE}" != "legacy" ]]; then
    if [[ "${DAEMON_MODE}" == "nb" ]]; then
      [[ -x "${nb_py}" ]] || die "hearthEngine=nb is set but venv-nb is missing at ${nb_py}"
      [[ -f "${sync_nb}" ]] || sync_nb="${CLONE_DIR}/scripts/hearth-sync-nb-launch-agent.sh"
      [[ -f "${sync_nb}" || -z "${SCRIPT_DIR:-}" ]] || sync_nb="${SCRIPT_DIR}/hearth-sync-nb-launch-agent.sh"
    fi
    if [[ ! -f "${sync_nb}" ]]; then
      if [[ "${DAEMON_MODE}" == "nb" && -f "${BUNDLED_NB_ROOT}/scripts/hearth-nb-bootstrap-bundled.sh" ]]; then
        log "com.hearth.nb sync deferred to Hearth.app"
        return 0
      fi
      die "hearth-nb LaunchAgent sync script missing; com.hearth.daemon stays loaded"
    fi
    log "Syncing com.hearth.nb after hearth-nb health check (hearthEngine=nb)"
    local nb_app=""
    if [[ "${DAEMON_MODE}" == "nb-protected" || -f "${BUNDLED_NB_ROOT}/manifest.json" ]]; then nb_app="${APP_INSTALL}"; fi
    if ! HEARTH_APP_PATH="${nb_app}" HEARTH_SYNC_LAUNCH_AGENT_LOAD=1 bash "${sync_nb}"; then
      die "hearth-nb LaunchAgent sync failed; com.hearth.daemon stays loaded when nb is not healthy"
    fi
    return 0
  fi
  if [[ ! -x "${sync_legacy}" ]]; then
    warn "LaunchAgent sync script missing under ${CLONE_DIR}"
    return 0
  fi
  if [[ ! -x "${legacy_py}" ]]; then
    log "com.hearth.daemon sync deferred until the legacy venv exists"
    return 0
  fi
  log "Syncing com.hearth.daemon LaunchAgent (packaged hearth-nb stays off)"
  HEARTH_SYNC_LAUNCH_AGENT_LOAD=1 bash "${sync_legacy}" || warn "LaunchAgent sync failed (non-fatal)"
}

launch_hearth() {
  [[ "${OPEN_APP}" != "1" ]] && return 0
  log "Launching fresh Hearth.app (use Right-click → Open on first launch if Gatekeeper warns)"
  open -a "${APP_INSTALL}" 2>/dev/null || open "${APP_INSTALL}"
  sleep 1
  osascript -e "tell application id \"${APP_BUNDLE_ID}\" to activate" 2>/dev/null || true
}

print_next_steps() {
  if [[ "${HEARTH_INSTALL_MODE}" == "bundled" ]]; then
    cat <<EOF

────────────────────────────────────────
Hearth install finished

  • Hearth.app:     ${APP_INSTALL}
  • Daemon:         com.hearth.daemon (packaged hearth-nb stays off unless hearthEngine is nb)
  • Ollama model:   ${MODEL}
  • Receipt:        $(hearth_receipt_path)

Next in the Hearth window (installer pre-fills completed steps when possible):
  • Ollama model "${MODEL}" and preserved Telegram token load from install-state
  • Tap **Install & start** when prompted (may run automatically)

  • $(hearth_telegram_install_status)

Uninstall: remove Hearth.app and run uninstall-dev.sh from a Hearth folder when available
  (Telegram token kept unless you pass --purge).

Logs: ~/Library/Application Support/Hearth/logs/
────────────────────────────────────────
EOF
    return 0
  fi
  cat <<EOF

────────────────────────────────────────
Hearth install finished

  • Hearth.app:     ${APP_INSTALL}
  • Repo (daemon):  ${CLONE_DIR}
  • Ollama model:   ${MODEL}
  • Python (venv):  ${RECEIPT_PYTHON_FOR_VENV}
  • Receipt:        $(hearth_receipt_path)

Next in the Hearth window (installer pre-fills completed steps when possible):
  • Repo, Ollama model "${MODEL}", and preserved Telegram token load from install-state
  • Tap **Edit** on a row only if you need to change something; otherwise **Install & start** (may run automatically)

  • $(hearth_telegram_install_status)

Uninstall (back to normal; Telegram token kept unless you pass --purge):
  gh api repos/${REPO_SLUG}/contents/scripts/uninstall-dev.sh -H 'Accept: application/vnd.github.raw' | bash

Logs: ~/Library/Application Support/Hearth/logs/
Guide: https://github.com/${REPO_SLUG}/blob/main/docs/test-on-your-mac.md
────────────────────────────────────────
EOF
}

run_install_dry_run() {
  log "Dry run: install libraries loaded"
  # Never write the real receipt in a dry run: it forces ollama_installed_by_hearth=1, which
  # would make a later `uninstall --remove-everything` brew-uninstall a pre-existing Ollama
  # (PIP-54: pytest on a dev Mac overwrote the real receipt this way).
  HOME="$(mktemp -d "${TMPDIR:-/tmp}/hearth-install-dry-run.XXXXXX")"
  export HOME
  if has_cmd python3; then
    local py
    py="$(command -v python3)"
    if python_supports_hearth_venv "${py}"; then
      RECEIPT_PYTHON_FOR_VENV="${py}"
      log "Dry run: python_supports_hearth_venv OK (${py})"
    else
      warn "Dry run: python_supports_hearth_venv failed (non-fatal for smoke)"
    fi
  fi
  RECEIPT_OLLAMA_INSTALLED_BY_HEARTH=1
  RECEIPT_OLLAMA_METHOD="brew"
  sync_install_receipt
  if python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if d.get("ollama_installed_by_hearth") else 1)' "$(hearth_receipt_path)"; then
    log "Dry run: install receipt records ollama_installed_by_hearth"
  else
    die "Dry run: receipt missing ollama_installed_by_hearth"
  fi
  log "Dry run complete (receipt path: $(hearth_receipt_path))"
}

main() {
  resolve_daemon_mode
  if [[ "${HEARTH_INSTALL_DRY_RUN:-0}" == "1" ]]; then
    run_install_dry_run
    exit 0
  fi
  require_macos
  run_mac_preflight
  select_ollama_model_for_this_mac
  if [[ "${HEARTH_INSTALL_MODE}" == "developer" ]]; then
    check_xcode_cli
    if [[ "${DAEMON_MODE}" == "nb" ]]; then
      select_python_for_nb_venv
    elif [[ "${DAEMON_MODE}" == "legacy" ]]; then
      select_python_for_legacy_venv
    fi
  else
    RECEIPT_PYTHON_FOR_VENV="bundled-in-app"
  fi

  log "Prerequisites (install mode: ${HEARTH_INSTALL_MODE})"
  log "Selected Ollama model: ${MODEL}"
  install_ollama
  ensure_ollama_running
  require_qwen4_ollama_version
  pull_base_model
  if [[ "${HEARTH_INSTALL_MODE}" == "developer" ]]; then
    clone_repo
  fi
  install_hearth_app
  ensure_hearth_ollama_variant
  if [[ "${HEARTH_INSTALL_MODE}" == "developer" ]]; then
    write_python_hint_for_bootstrap
  fi
  configure_dev_test_app_defaults
  ensure_telegram_token_preserved
  install_protected_runtime_if_enabled
  sync_install_receipt "${DAEMON_MODE}"
  hearth_write_install_state
  log "Wrote install state to $(hearth_install_state_path)"
  bootstrap_nb_venv_if_selected
  install_hearth_nb_dev_editable
  sync_launch_agent_if_ready
  launch_hearth
  print_next_steps
}

main "$@"
