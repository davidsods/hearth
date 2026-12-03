#!/usr/bin/env bash
# hearth-first-run-check.sh — fresh-Mac-style install path + logged checks (HEA-29 groundwork).
# Resets with uninstall-dev.sh (HEA-35), installs without gh on PATH, then verifies state.
# Does not edit .env, send Telegram, open System Settings, or run git reset --hard.
#
# Usage:
#   ~/hearth/scripts/hearth-first-run-check.sh
#   ~/hearth/scripts/hearth-first-run-check.sh --post-install   # after manual onboarding
#   HEARTH_FIRST_RUN_DRY_RUN=1 ~/hearth/scripts/hearth-first-run-check.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/hearth-python.sh disable=SC1091
source "${SCRIPT_DIR}/lib/hearth-python.sh"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
LOG_FILE="${HEARTH_FIRST_RUN_LOG:-${HOME}/.hearth/first-run-check.log}"
APP_PATH="${HEARTH_APP_PATH:-/Applications/Hearth.app}"
APP_BUNDLE_ID="com.hearth.app"
SUP="${HOME}/Library/Application Support/Hearth"
LA_LABEL="com.hearth.daemon"
LA_DOMAIN="gui/$(id -u)/${LA_LABEL}"
POST_INSTALL=0
DRY_RUN="${HEARTH_FIRST_RUN_DRY_RUN:-0}"
VERIFY_REPEAT="${HEARTH_FIRST_RUN_VERIFY_REPEAT:-1}"
OVERALL=0

mkdir -p "${HOME}/.hearth"

redact() {
  sed -E \
    -e 's/[0-9]{6,}:[A-Za-z0-9_-]{25,}/<REDACTED>/g' \
    -e 's/[0-9]{8,}/<CHAT_ID>/g' \
    -e 's/HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=[0-9,]+/HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=<REDACTED>/g'
}

log_line() {
  printf '%s\n' "$*" | redact | tee -a "${LOG_FILE}"
}

step_pass() {
  log_line "PASS: $*"
}

step_fail() {
  log_line "FAIL: $*"
  OVERALL=1
}

step_skip() {
  log_line "SKIP: $*"
}

on_macos() {
  [[ "$(uname -s)" == "Darwin" ]]
}

print_help() {
  cat <<'EOF'
hearth-first-run-check.sh — log a stranger-style install + verification on your Mac.

  hearth-first-run-check.sh [--help]
  hearth-first-run-check.sh --post-install
  HEARTH_FIRST_RUN_DRY_RUN=1 hearth-first-run-check.sh

Full run (default):
  1. Records starting state (no secrets).
  2. uninstall-dev.sh --remove-everything --yes (HEA-35).
  3. install-dev.sh with GitHub CLI removed from PATH (bundled download path).
  4. python -m hearth_daemon --preflight, menu-bar process, onboarding flag, LaunchAgent.
  5. hearth-mac-verify.sh --no-pull --checks-only when --post-install, else mac-verify-preflight only.

Never prints Telegram tokens or chat ids. Never edits Application Support/.env or sends Telegram.
Log: ~/.hearth/first-run-check.log

After the script, complete onboarding in Hearth and send the first Telegram message by hand.
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --help|-h)
        print_help
        exit 0
        ;;
      --post-install)
        POST_INSTALL=1
        ;;
      --dry-run)
        DRY_RUN=1
        ;;
      *)
        printf 'error: unknown argument: %s\n' "$1" >&2
        print_help >&2
        exit 2
        ;;
    esac
    shift
  done
}

path_without_gh() {
  local part built=""
  local old_ifs="${IFS}"
  IFS=':'
  for part in ${PATH:-}; do
    [[ -n "${part}" ]] || continue
    if [[ -x "${part}/gh" ]]; then
      continue
    fi
    if [[ -z "${built}" ]]; then
      built="${part}"
    else
      built="${built}:${part}"
    fi
  done
  IFS="${old_ifs}"
  printf '%s' "${built}"
}

bool_plist_onboarding() {
  if ! command -v defaults >/dev/null 2>&1; then
    printf 'unknown'
    return 0
  fi
  if defaults read "${APP_BUNDLE_ID}" hearth.onboarding.completed 2>/dev/null | grep -qE '^1|true|YES'; then
    printf 'completed'
  else
    printf 'incomplete'
  fi
}

launch_agent_loaded() {
  launchctl print "${LA_DOMAIN}" >/dev/null 2>&1
}

record_starting_state() {
  log_line "=== hearth-first-run-check ==="
  log_line "started: $(date '+%Y-%m-%d %H:%M:%S %Z')"
  log_line "--- starting state ---"
  if [[ -d "${APP_PATH}" ]]; then
    log_line "starting.app: present"
  else
    log_line "starting.app: absent"
  fi
  if pgrep -xq Hearth 2>/dev/null; then
    log_line "starting.hearth_process: running"
  else
    log_line "starting.hearth_process: not_running"
  fi
  if launch_agent_loaded; then
    log_line "starting.launch_agent: loaded"
  else
    log_line "starting.launch_agent: not_loaded"
  fi
  log_line "starting.onboarding: $(bool_plist_onboarding)"
  if [[ -f "${SUP}/install-receipt.json" ]]; then
    log_line "starting.receipt: present"
  else
    log_line "starting.receipt: absent"
  fi
  step_pass "recorded starting state"
}

run_remove_everything() {
  log_line "--- reset (HEA-35 remove-everything) ---"
  if [[ "${DRY_RUN}" == "1" ]]; then
    step_skip "would run uninstall-dev.sh --remove-everything --yes"
    return 0
  fi
  set +e
  local out rc
  out="$(bash "${SCRIPT_DIR}/uninstall-dev.sh" --remove-everything --yes 2>&1)"
  rc=$?
  set -e
  printf '%s\n' "${out}" | redact | tee -a "${LOG_FILE}"
  if [[ "${rc}" -eq 0 ]]; then
    step_pass "remove-everything uninstall"
  else
    step_fail "remove-everything uninstall exited ${rc}"
  fi
}

run_fresh_install() {
  log_line "--- fresh install (bundled, gh hidden from PATH) ---"
  if [[ "${DRY_RUN}" == "1" ]]; then
    step_skip "would run install-dev.sh with HEARTH_INSTALL_MODE=bundled and gh stripped from PATH"
    return 0
  fi
  local path_no_gh
  path_no_gh="$(path_without_gh)"
  if command -v gh >/dev/null 2>&1; then
    log_line "install: gh was on PATH — using PATH without gh for this step"
  fi
  set +e
  local out rc
  out="$(
    env PATH="${path_no_gh}" \
      HEARTH_INSTALL_MODE=bundled \
      HEARTH_DEVELOPER_INSTALL=0 \
      HEARTH_OPEN_APP=1 \
      bash "${SCRIPT_DIR}/install-dev.sh" 2>&1
  )"
  rc=$?
  set -e
  printf '%s\n' "${out}" | redact | tee -a "${LOG_FILE}"
  if [[ "${rc}" -eq 0 ]]; then
    step_pass "bundled install without gh"
  else
    step_fail "install-dev.sh exited ${rc}"
  fi
}

run_daemon_module_preflight() {
  log_line "--- python -m hearth_daemon --preflight ---"
  if [[ "${DRY_RUN}" == "1" ]]; then
    step_skip "would run python -m hearth_daemon --preflight"
    return 0
  fi
  if ! hearth_resolve_python; then
    step_fail "$(hearth_python_missing_message)"
    return 0
  fi
  set +e
  local out rc
  out="$(
    "${HEARTH_PYTHON}" -m hearth_daemon --preflight 2>&1
  )"
  rc=$?
  set -e
  printf '%s\n' "${out}" | redact | tee -a "${LOG_FILE}"
  if [[ "${rc}" -eq 0 ]]; then
    step_pass "hearth_daemon --preflight"
  else
    step_fail "hearth_daemon --preflight exited ${rc}"
  fi
}

check_menu_bar_process() {
  log_line "--- menu-bar app process ---"
  if [[ "${DRY_RUN}" == "1" ]]; then
    step_skip "would check pgrep Hearth"
    return 0
  fi
  if pgrep -xq Hearth 2>/dev/null; then
    step_pass "Hearth.app process is running"
  else
    step_fail "Hearth.app process is not running (expected after install opens the app)"
  fi
}

check_onboarding_state() {
  log_line "--- onboarding state ---"
  if [[ "${DRY_RUN}" == "1" ]]; then
    step_skip "would read hearth.onboarding.completed"
    return 0
  fi
  local state
  state="$(bool_plist_onboarding)"
  log_line "onboarding.state=${state}"
  if [[ "${POST_INSTALL}" == "1" ]]; then
    if [[ "${state}" == "completed" ]]; then
      step_pass "onboarding completed"
    else
      step_fail "onboarding still incomplete (finish Welcome flow first)"
    fi
    return 0
  fi
  if [[ "${state}" == "incomplete" ]]; then
    step_pass "onboarding incomplete (expected right after fresh install)"
  elif [[ "${state}" == "completed" ]]; then
    step_fail "onboarding already completed (unexpected after remove-everything)"
  else
    step_skip "onboarding state unknown (defaults unavailable)"
  fi
}

check_launch_agent() {
  log_line "--- LaunchAgent ---"
  if [[ "${DRY_RUN}" == "1" ]]; then
    step_skip "would check LaunchAgent ${LA_LABEL}"
    return 0
  fi
  local plist="${HOME}/Library/LaunchAgents/${LA_LABEL}.plist"
  if [[ "${POST_INSTALL}" == "1" ]]; then
    if launch_agent_loaded; then
      step_pass "LaunchAgent loaded"
    else
      step_fail "LaunchAgent not loaded after onboarding"
    fi
    return 0
  fi
  if [[ -f "${plist}" ]] && launch_agent_loaded; then
    step_pass "LaunchAgent already loaded"
  elif [[ -f "${plist}" ]]; then
    step_skip "LaunchAgent plist present but not loaded yet (Install & start in the app)"
  else
    step_pass "LaunchAgent not loaded yet (expected until Install & start)"
  fi
}

check_daemon_via_mac_verify() {
  log_line "--- hearth-mac-verify (no Telegram) ---"
  if [[ "${DRY_RUN}" == "1" ]]; then
    step_skip "would run mac-verify-preflight or hearth-mac-verify --checks-only"
    return 0
  fi
  set +e
  local out rc
  if [[ "${POST_INSTALL}" == "1" ]]; then
    local args=(--no-pull --checks-only)
    if [[ "${VERIFY_REPEAT}" =~ ^[0-9]+$ ]] && [[ "${VERIFY_REPEAT}" -gt 1 ]]; then
      args+=(--repeat "${VERIFY_REPEAT}")
    fi
    out="$(bash "${SCRIPT_DIR}/hearth-mac-verify.sh" "${args[@]}" 2>&1)"
    rc=$?
  else
    out="$(bash "${SCRIPT_DIR}/mac-verify-preflight.sh" 2>&1)"
    rc=$?
  fi
  set -e
  printf '%s\n' "${out}" | redact | tee -a "${LOG_FILE}"
  if [[ "${rc}" -eq 0 ]]; then
    if [[ "${POST_INSTALL}" == "1" ]]; then
      step_pass "hearth-mac-verify --checks-only"
    else
      step_pass "mac-verify-preflight (same gate as hearth-mac-verify step 1)"
    fi
  else
    if [[ "${POST_INSTALL}" == "1" ]]; then
      step_fail "hearth-mac-verify --checks-only exited ${rc}"
    else
      step_fail "mac-verify-preflight exited ${rc}"
    fi
  fi
}

print_manual_steps() {
  log_line "--- manual steps (not automated) ---"
  log_line "1. In Hearth Welcome, finish Telegram token paste and tap Install & start."
  log_line "2. Confirm the menu bar flame shows running (no script will click permission dialogs)."
  log_line "3. Send your first Telegram message to the bot and wait for a reply (human step)."
  log_line "4. Re-run: hearth-first-run-check.sh --post-install to verify daemon + LaunchAgent."
}

run_dry_run_non_macos() {
  log_line "dry-run: non-macOS or HEARTH_FIRST_RUN_DRY_RUN=1 — skipping destructive steps"
  record_starting_state
  run_remove_everything
  run_fresh_install
  run_daemon_module_preflight
  check_menu_bar_process
  check_onboarding_state
  check_launch_agent
  check_daemon_via_mac_verify
  print_manual_steps
  log_line "RESULT: PASS (dry-run)"
  exit 0
}

main() {
  parse_args "$@"
  : >"${LOG_FILE}"
  if [[ "${DRY_RUN}" == "1" ]] && ! on_macos; then
    run_dry_run_non_macos
  fi
  if ! on_macos; then
    log_line "FAIL: hearth-first-run-check requires macOS (use --help or HEARTH_FIRST_RUN_DRY_RUN=1 on Linux CI)"
    exit 1
  fi
  if [[ "${DRY_RUN}" == "1" ]]; then
    run_dry_run_non_macos
  fi

  if [[ "${POST_INSTALL}" != "1" ]]; then
    record_starting_state
    run_remove_everything
    run_fresh_install
  else
    log_line "=== hearth-first-run-check (post-install) ==="
    log_line "started: $(date '+%Y-%m-%d %H:%M:%S %Z')"
  fi

  run_daemon_module_preflight
  check_menu_bar_process
  check_onboarding_state
  check_launch_agent
  check_daemon_via_mac_verify
  print_manual_steps

  if [[ "${OVERALL}" -eq 0 ]]; then
    log_line "RESULT: PASS"
    exit 0
  fi
  log_line "RESULT: FAIL (see steps above)"
  exit 1
}

main "$@"