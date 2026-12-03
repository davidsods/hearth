#!/usr/bin/env bash
# Resolve and source install-receipt.sh from a checkout path or after gh api pipe bootstrap.
# Sourced by install-dev.sh / uninstall-dev.sh (never executed directly).

hearth_fetch_github_raw() {
  local repo_path="$1"
  local dest="$2"
  local repo="${HEARTH_GITHUB_REPO:-davidsods/hearth}"
  local api="repos/${repo}/contents/${repo_path}"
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

hearth_source_install_receipt_from_checkout() {
  # shellcheck source=lib/install-receipt.sh
  source "${SCRIPT_DIR}/lib/install-receipt.sh"
  # shellcheck source=lib/hearth-app-lifecycle.sh
  source "${SCRIPT_DIR}/lib/hearth-app-lifecycle.sh"
}

hearth_source_install_receipt_piped() {
  local staging="$1"
  hearth_fetch_github_raw "scripts/lib/install-receipt.sh" "${staging}/install-receipt.sh"
  hearth_fetch_github_raw "scripts/lib/hearth-app-lifecycle.sh" "${staging}/hearth-app-lifecycle.sh"
  # shellcheck source=/dev/null
  source "${staging}/install-receipt.sh"
  # shellcheck source=/dev/null
  source "${staging}/hearth-app-lifecycle.sh"
}