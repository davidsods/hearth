#!/usr/bin/env bash
# HEA-75/76/78 manual Telegram checks on David's Mac.
#
# Three rounds: create/list/delete a note, save/recall/forget a person,
# then state a decision and ask what was decided. One daemon restart
# recalls the decision from hearth.db.
#
# Never prints the bot token or chat ids. Does not call getUpdates.
#
# Usage (repo root or anywhere):
#   ./scripts/hearth-notebook-telegram-test.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
E2E="$ROOT/scripts/hearth-telegram-e2e.sh"
[ -x "$E2E" ] || { echo "Missing $E2E"; exit 2; }

run_round() {
  local n="$1"
  echo "=== notebook round $n ==="
  "$E2E" "Note that the wifi code is in the drawer" "Saved"
  "$E2E" "What notes do I have?" "wifi"
  "$E2E" "Forget the note about wifi" "Forgot"
  "$E2E" "My sister is Maya" "Maya"
  "$E2E" "Who is Maya?" "sister"
  "$E2E" "Forget Maya" "Forgot"
  "$E2E" "We decided to send the landlord letter on Friday."
  "$E2E" "What did we decide about the landlord letter?" "landlord"
}

echo "=== HEA-75/76/78 notebook Telegram test ==="
for i in 1 2 3; do
  run_round "$i"
done

echo "=== restart then recall the decision ==="
launchctl kickstart -k "gui/$(id -u)/com.hearth.daemon" 2>/dev/null || true
sleep 8
"$ROOT/scripts/hearth-mac-verify.sh" preflight >/dev/null || {
  echo "Daemon unstable after restart"
  exit 2
}
"$E2E" "What did we decide about the landlord letter?" "landlord"
"$E2E" "What notes do I have?" "don't have"

echo "PASS: notes, people, and conversation recall (3 rounds + restart)"
