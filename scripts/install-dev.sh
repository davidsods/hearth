#!/usr/bin/env bash
# Idempotent Mac setup for non-developer Hearth testing (davidsods/hearth).
# Installs Ollama + model, clones repo for daemon bootstrap, installs latest release Hearth.app.
set -euo pipefail

REPO_SLUG="${HEARTH_GITHUB_REPO:-davidsods/hearth}"
REPO_URL="${HEARTH_REPO_URL:-https://github.com/${REPO_SLUG}.git}"
CLONE_DIR="${HEARTH_REPO_DIR:-${HOME}/hearth}"
APP_INSTALL="${HEARTH_APP_PATH:-/Applications/Hearth.app}"
MODEL="${HEARTH_OLLAMA_MODEL:-llama3.2}"
SKIP_OLLAMA_PULL="${HEARTH_SKIP_OLLAMA_PULL:-0}"
SKIP_RELEASE="${HEARTH_SKIP_RELEASE_DOWNLOAD:-0}"
OPEN_APP="${HEARTH_OPEN_APP:-1}"

log() { printf '==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

on_macos() {
  [[ "$(uname -s)" == "Darwin" ]]
}

has_cmd() {
  command -v "$1" >/dev/null 2>&1
}

require_macos() {
  on_macos || die "This script must run on macOS (Apple Silicon M-series MacBook/Mac)."
}

check_arch() {
  local arch
  arch="$(uname -m)"
  if [[ "${arch}" != "arm64" ]]; then
    warn "Expected Apple Silicon (arm64); found ${arch}. Hearth beta targets M-series Macs."
  fi
}

check_macos_version() {
  local major
  major="$(sw_vers -productVersion | cut -d. -f1)"
  if [[ "${major}" -lt 14 ]]; then
    warn "macOS 14 (Sonoma) or newer is recommended; you have $(sw_vers -productVersion)."
  fi
}

check_python() {
  if has_cmd python3; then
    local ver
    ver="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
    local maj min
    maj="${ver%%.*}"
    min="${ver#*.}"
    if [[ "${maj}" -lt 3 ]] || { [[ "${maj}" -eq 3 ]] && [[ "${min}" -lt 11 ]]; }; then
      warn "Python 3.11+ is required for the daemon venv; found ${ver}. Install Xcode Command Line Tools: xcode-select --install"
    fi
  else
    warn "python3 not found. Install Xcode Command Line Tools: xcode-select --install"
  fi
}

check_xcode_cli() {
  if ! xcode-select -p >/dev/null 2>&1; then
    warn "Xcode Command Line Tools not detected (needed for git clone). Run: xcode-select --install"
  fi
}

ram_hint() {
  local mem_bytes
  mem_bytes="$(sysctl -n hw.memsize 2>/dev/null || echo 0)"
  local mem_gb=$((mem_bytes / 1024 / 1024 / 1024))
  if [[ "${mem_gb}" -gt 0 && "${mem_gb}" -le 8 ]]; then
    warn "About ${mem_gb} GB RAM detected. For 8 GB MacBooks use HEARTH_OLLAMA_MODEL=llama3.2:1b (~1.3 GB download)."
  fi
}

gh_authenticated() {
  has_cmd gh && gh auth status >/dev/null 2>&1
}

missing_github_auth_die() {
  die "Cannot download from private repo ${REPO_SLUG} without GitHub auth.
Install and log in:  brew install gh && gh auth login
Or set GITHUB_TOKEN with repo read access, then re-run.
Guide: https://github.com/${REPO_SLUG}/blob/main/docs/test-on-your-mac.md"
}

install_ollama() {
  if has_cmd ollama; then
    log "Ollama already installed ($(command -v ollama))"
    return 0
  fi
  if has_cmd brew; then
    log "Installing Ollama via Homebrew"
    brew install ollama
    return 0
  fi
  log "Homebrew not found (brew is recommended for gh and private-repo access)"
  cat <<'EOF' >&2
  Optional — install Homebrew, then GitHub CLI:
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    brew install gh && gh auth login

  Continuing with the official Ollama installer (no Homebrew required).
EOF
  log "Installing Ollama via official installer"
  local tmp
  tmp="$(mktemp -d)"
  trap 'rm -rf "${tmp}"' RETURN
  curl -fsSL -o "${tmp}/Ollama.dmg" "https://ollama.com/download/Ollama.dmg"
  hdiutil attach "${tmp}/Ollama.dmg" -nobrowse -quiet
  cp -R "/Volumes/Ollama/Ollama.app" /Applications/ 2>/dev/null || cp -R "/Volumes/Ollama 1/Ollama.app" /Applications/ 2>/dev/null || \
    die "Could not find Ollama.app in the mounted DMG"
  hdiutil detach "$(hdiutil info | grep -m1 '/Volumes/Ollama' | awk '{print $1}')" -quiet 2>/dev/null || true
  log "Open Ollama from Applications once if the menu bar icon does not appear."
}

ensure_ollama_running() {
  if curl -fsS "http://127.0.0.1:11434/api/tags" >/dev/null 2>&1; then
    log "Ollama API is reachable"
    return 0
  fi
  if [[ -d /Applications/Ollama.app ]]; then
    log "Starting Ollama.app"
    open -a Ollama 2>/dev/null || true
    sleep 3
  fi
  if ! curl -fsS "http://127.0.0.1:11434/api/tags" >/dev/null 2>&1; then
    warn "Ollama API not responding. Open Ollama from Applications or run: ollama serve"
  fi
}

pull_model() {
  [[ "${SKIP_OLLAMA_PULL}" == "1" ]] && { log "Skipping model pull (HEARTH_SKIP_OLLAMA_PULL=1)"; return 0; }
  has_cmd ollama || die "ollama CLI missing after install"
  log "Pulling model: ${MODEL}"
  ollama pull "${MODEL}"
}

clone_repo() {
  if [[ -d "${CLONE_DIR}/src/hearth_daemon" ]]; then
    log "Hearth sources already at ${CLONE_DIR}"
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

latest_release_zip_via_api() {
  [[ -n "${GITHUB_TOKEN:-}" ]] || return 1
  local api="https://api.github.com/repos/${REPO_SLUG}/releases/latest"
  local json asset_api
  json="$(curl -fsSL \
    -H "Accept: application/vnd.github+json" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    "${api}")" || return 1
  asset_api="$(printf '%s' "${json}" | release_zip_asset_url_from_json)" || return 1
  printf '%s' "${asset_api}"
}

download_release_zip_gh() {
  local dest_dir="$1"
  gh release download --repo "${REPO_SLUG}" --pattern 'Hearth-*.zip' --dir "${dest_dir}" --clobber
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

  if [[ -d "${APP_INSTALL}" ]]; then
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
  trap 'rm -rf "${tmp}"' RETURN

  if gh_authenticated; then
    log "Downloading latest release via gh (${REPO_SLUG})"
    if download_release_zip_gh "${tmp}"; then
      zip="$(find "${tmp}" -maxdepth 1 -name 'Hearth-*.zip' -print -quit)"
      [[ -n "${zip}" ]] && downloaded=1
    fi
  fi

  if [[ "${downloaded}" != "1" && -n "${GITHUB_TOKEN:-}" ]]; then
    local asset_api
    asset_api="$(latest_release_zip_via_api)" || true
    if [[ -n "${asset_api:-}" ]]; then
      zip="${tmp}/Hearth.zip"
      log "Downloading release asset via GitHub API (GITHUB_TOKEN)"
      curl -fsSL \
        -H "Accept: application/octet-stream" \
        -H "Authorization: Bearer ${GITHUB_TOKEN}" \
        -H "X-GitHub-Api-Version: 2022-11-28" \
        -o "${zip}" \
        "${asset_api}"
      downloaded=1
    fi
  fi

  if [[ "${downloaded}" != "1" ]]; then
    missing_github_auth_die
  fi

  install_hearth_app_from_zip "${zip}"
}

launch_hearth() {
  [[ "${OPEN_APP}" != "1" ]] && return 0
  log "Opening Hearth (use Right-click → Open on first launch if Gatekeeper warns)"
  open -a "${APP_INSTALL}" 2>/dev/null || open "${APP_INSTALL}"
}

print_next_steps() {
  cat <<EOF

────────────────────────────────────────
Hearth install finished

  • Hearth.app:     ${APP_INSTALL}
  • Repo (daemon):  ${CLONE_DIR}
  • Ollama model:   ${MODEL}

Next in the Hearth window:
  1. Repo path → ${CLONE_DIR}
  2. Ollama step → model name "${MODEL}", click Check again
  3. Telegram → easiest first channel (@BotFather token)
  4. iMessage → Skip for now, unless you need it
  5. Install & start → look for the menu bar flame icon

Logs: ~/Library/Application Support/Hearth/logs/
Guide: https://github.com/${REPO_SLUG}/blob/main/docs/test-on-your-mac.md
────────────────────────────────────────
EOF
}

main() {
  require_macos
  check_arch
  check_macos_version
  check_python
  check_xcode_cli
  ram_hint

  log "Prerequisites"
  install_ollama
  ensure_ollama_running
  pull_model
  clone_repo
  install_hearth_app
  launch_hearth
  print_next_steps
}

main "$@"