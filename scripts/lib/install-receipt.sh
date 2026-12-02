#!/usr/bin/env bash
# shellcheck shell=bash disable=SC2034
# Shared install receipt helpers for install-dev.sh / uninstall-dev.sh.
# Receipt format version 1 — JSON at Application Support/Hearth/install-receipt.json

HEARTH_RECEIPT_VERSION=1
HEARTH_RECEIPT_REL="${HEARTH_RECEIPT_REL:-Library/Application Support/Hearth/install-receipt.json}"
HEARTH_INSTALLER_MARKER=".hearth-installer-managed"
HEARTH_TOKEN_PRESERVE_PATH="${HEARTH_TELEGRAM_TOKEN_FILE:-${HOME}/.hearth/telegram-bot-token}"
HEARTH_INSTALL_STATE_REL="${HEARTH_INSTALL_STATE_REL:-Library/Application Support/Hearth/install-state.json}"
HEARTH_INSTALL_STATE_VERSION=1

hearth_receipt_path() {
  printf '%s/%s' "${HOME}" "${HEARTH_RECEIPT_REL}"
}

# Write receipt JSON from bash associative data via python3 (always available on macOS).
hearth_write_receipt() {
  local receipt_path
  receipt_path="$(hearth_receipt_path)"
  mkdir -p "$(dirname "${receipt_path}")"
  python3 - "${receipt_path}" "$@" <<'PY'
import json, sys
from datetime import datetime, timezone

dest = sys.argv[1]
payload = json.loads(sys.argv[2])
payload.setdefault("receipt_version", 1)
payload.setdefault("updated_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
with open(dest, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2)
    f.write("\n")
PY
}

hearth_read_receipt() {
  local receipt_path
  receipt_path="$(hearth_receipt_path)"
  [[ -f "${receipt_path}" ]] || return 1
  python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))))' "${receipt_path}"
}

hearth_receipt_field() {
  local field="$1"
  local receipt_path
  receipt_path="$(hearth_receipt_path)"
  [[ -f "${receipt_path}" ]] || return 1
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get(sys.argv[2], ""))' "${receipt_path}" "${field}" 2>/dev/null
}

hearth_install_state_path() {
  printf '%s/%s' "${HOME}" "${HEARTH_INSTALL_STATE_REL}"
}

hearth_telegram_token_present() {
  if [[ -f "${HEARTH_TOKEN_PRESERVE_PATH}" ]]; then
    local token
    token="$(tr -d '[:space:]' < "${HEARTH_TOKEN_PRESERVE_PATH}")"
    if [[ -n "${token}" ]]; then
      return 0
    fi
  fi
  local env_file="${HOME}/Library/Application Support/Hearth/.env"
  [[ -f "${env_file}" ]] || return 1
  python3 - "${env_file}" <<'PY'
import sys
path = sys.argv[1]
for line in open(path, encoding="utf-8"):
    line = line.strip()
    if line.startswith("HEARTH_TELEGRAM_BOT_TOKEN="):
        val = line.split("=", 1)[1].strip()
        if val:
            raise SystemExit(0)
raise SystemExit(1)
PY
}

hearth_write_install_state() {
  export HEARTH_STATE_REPO="${CLONE_DIR:-${HOME}/hearth}"
  export HEARTH_STATE_MODEL="${MODEL:-llama3.2}"
  export HEARTH_STATE_VERSION="${HEARTH_INSTALL_STATE_VERSION}"
  export HEARTH_STATE_TOKEN_PRESENT=0
  export HEARTH_STATE_DAEMON_PLIST=0
  hearth_telegram_token_present && export HEARTH_STATE_TOKEN_PRESENT=1
  [[ -f "${HOME}/Library/LaunchAgents/com.hearth.daemon.plist" ]] && export HEARTH_STATE_DAEMON_PLIST=1
  local dest
  dest="$(hearth_install_state_path)"
  mkdir -p "$(dirname "${dest}")"
  python3 - "${dest}" <<'PY'
import datetime, json, os, sys

dest = sys.argv[1]
payload = {
    "state_version": int(os.environ["HEARTH_STATE_VERSION"]),
    "written_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "repo_path": os.environ["HEARTH_STATE_REPO"],
    "ollama_model": os.environ["HEARTH_STATE_MODEL"],
    "token_present": os.environ.get("HEARTH_STATE_TOKEN_PRESENT") == "1",
    "daemon_launchagent_installed": os.environ.get("HEARTH_STATE_DAEMON_PLIST") == "1",
    "dev_test_install": True,
    "channels": "telegram-only",
}
with open(dest, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2)
    f.write("\n")
PY
}