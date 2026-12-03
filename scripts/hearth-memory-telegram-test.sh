#!/usr/bin/env bash
# HEA-41 manual Telegram memory regression on David's Mac (Pip can run this).
#
# Proves: natural save, recall after daemon restart, correction, forget.
# Never prints bot tokens or chat ids. Does not call getUpdates.
#
# Usage (from repo root or anywhere):
#   ./scripts/hearth-memory-telegram-test.sh
#
# Requires: hearth daemon stable, ~/.hearth/tg-drive, Application Support DB.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
E2E="$ROOT/scripts/hearth-telegram-e2e.sh"
[ -x "$E2E" ] || { echo "Missing $E2E"; exit 2; }

restart_daemon() {
  launchctl kickstart -k "gui/$(id -u)/com.hearth.daemon" 2>/dev/null || true
  sleep 8
  "$ROOT/scripts/hearth-mac-verify.sh" preflight >/dev/null || {
    echo "Daemon unstable after restart"
    exit 2
  }
}

echo "=== HEA-41 memory Telegram test ==="

"$E2E" "I'm allergic to peanuts" "Got it"
restart_daemon
"$E2E" "Suggest a snack for me" "peanut"
"$E2E" "actually I'm not allergic to peanuts" "Updated"
"$E2E" "forget that" "Forgot"

echo "PASS: memory save, restart recall, correction, forget"