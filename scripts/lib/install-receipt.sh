#!/usr/bin/env bash
# shellcheck shell=bash disable=SC2034
# Shared install receipt helpers for install-dev.sh / uninstall-dev.sh.
# Receipt format version 1 — JSON at Application Support/Hearth/install-receipt.json

HEARTH_RECEIPT_VERSION=1
HEARTH_RECEIPT_REL="${HEARTH_RECEIPT_REL:-Library/Application Support/Hearth/install-receipt.json}"
HEARTH_INSTALLER_MARKER=".hearth-installer-managed"
HEARTH_TOKEN_PRESERVE_PATH="${HEARTH_TELEGRAM_TOKEN_FILE:-${HOME}/.hearth/telegram-bot-token}"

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