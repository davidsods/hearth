#!/usr/bin/env bash
# shellcheck shell=bash disable=SC2034
# Graceful Hearth.app quit before replacing the bundle (never touches daemon/Telegram/Ollama).

HEARTH_APP_BUNDLE_ID="${HEARTH_APP_BUNDLE_ID:-com.hearth.app}"
HEARTH_APP_PROCESS_NAME="${HEARTH_APP_PROCESS_NAME:-Hearth}"

hearth_app_is_running() {
  pgrep -x "${HEARTH_APP_PROCESS_NAME}" >/dev/null 2>&1
}

quit_hearth_app_before_replace() {
  if ! hearth_app_is_running; then
    return 0
  fi
  printf '%s\n' "==> Hearth.app is running; quitting before replacing the installed bundle"
  osascript -e "tell application id \"${HEARTH_APP_BUNDLE_ID}\" to quit" 2>/dev/null || true
  local waited=0
  while hearth_app_is_running && [[ "${waited}" -lt 20 ]]; do
    sleep 0.5
    waited=$((waited + 1))
  done
  if hearth_app_is_running; then
    printf 'warning: Hearth.app did not exit within 10s; sending TERM to process %s\n' \
      "${HEARTH_APP_PROCESS_NAME}" >&2
    pkill -x "${HEARTH_APP_PROCESS_NAME}" 2>/dev/null || true
    sleep 1
  fi
  if hearth_app_is_running; then
    printf 'warning: Hearth.app still running; SIGKILL as last resort\n' >&2
    pkill -9 -x "${HEARTH_APP_PROCESS_NAME}" 2>/dev/null || true
    sleep 0.5
  fi
}