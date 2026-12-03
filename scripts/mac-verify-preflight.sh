#!/usr/bin/env bash
# mac-verify-preflight.sh — environment checks before hearth-mac-verify (no clicks, no sends).
# Exit: 0 ok, 10 locked, 11 permission, 12 display asleep, 13 battery low, 14 telegram chat, 15 telegram focus.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export PYTHONPATH="${REPO_ROOT}/src${PYTHONPATH:+:$PYTHONPATH}"

HEARTH_PREFLIGHT="${HEARTH_PREFLIGHT:-$HOME/.hearth/hearth-preflight}"
TG_DRIVE="${HEARTH_TG_DRIVE:-$HOME/.hearth/tg-drive}"
BATTERY_THRESHOLD="${HEARTH_VERIFY_BATTERY_MIN:-30}"

redact() { sed -E 's/[0-9]{6,}:[A-Za-z0-9_-]{25,}/<REDACTED>/g'; }

fail_check() {
  local code="$1"
  local check="$2"
  local reason="$3"
  printf 'PREFLIGHT %s: FAIL (%s)\n' "$check" "$reason"
  exit "$code"
}

pass_check() {
  local check="$1"
  local detail="${2:-ok}"
  printf 'PREFLIGHT %s: PASS (%s)\n' "$check" "$detail"
}

# --- battery (pmset) ---
BATT="$(pmset -g batt 2>/dev/null || true)"
BATT_TMP="$(mktemp)"
printf '%s' "$BATT" >"$BATT_TMP"
BATT_FAIL="$(python3 -c "
from pathlib import Path
from hearth_daemon.mac_verify_env import check_battery_low
text = Path('$BATT_TMP').read_text(encoding='utf-8')
f = check_battery_low(text, threshold_percent=${BATTERY_THRESHOLD})
if f:
    print(f'{f.exit_code}|{f.reason}')
")"
rm -f "$BATT_TMP"
if [[ -n "${BATT_FAIL}" ]]; then
  code="${BATT_FAIL%%|*}"
  reason="${BATT_FAIL#*|}"
  fail_check "$code" "battery" "$reason"
fi
pass_check "battery" "power ok"

# --- swift: lock, display asleep, permission banners ---
if [[ ! -x "$HEARTH_PREFLIGHT" ]]; then
  fail_check 1 "preflight" "hearth-preflight missing (run build-tg-tools.sh)"
fi
PREC=0
PREF_OUT="$("$HEARTH_PREFLIGHT" 2>&1)" || PREC=$?
echo "$PREF_OUT" | redact

PREF_TMP="$(mktemp)"
printf '%s' "$PREF_OUT" >"$PREF_TMP"
LOCK_FAIL="$(python3 -c "
from pathlib import Path
from hearth_daemon.mac_verify_env import check_locked_preflight
text = Path('$PREF_TMP').read_text(encoding='utf-8')
f = check_locked_preflight(${PREC}, text)
if f: print(f'{f.exit_code}|{f.reason}')
")"
DISP_FAIL="$(python3 -c "
from pathlib import Path
from hearth_daemon.mac_verify_env import check_display_asleep_preflight_output
text = Path('$PREF_TMP').read_text(encoding='utf-8')
f = check_display_asleep_preflight_output(text, ${PREC})
if f: print(f'{f.exit_code}|{f.reason}')
")"
rm -f "$PREF_TMP"

if [[ -n "${LOCK_FAIL}" ]]; then
  code="${LOCK_FAIL%%|*}"
  reason="${LOCK_FAIL#*|}"
  fail_check "$code" "locked" "$reason"
fi
pass_check "locked" "session unlocked"

if [[ -n "${DISP_FAIL}" ]]; then
  code="${DISP_FAIL%%|*}"
  reason="${DISP_FAIL#*|}"
  fail_check "$code" "display" "$reason"
fi
pass_check "display" "awake"

if [[ "$PREC" -eq 11 ]]; then
  fail_check 11 "permission" "macOS permission dialog visible — resolve manually"
fi
if [[ "$PREC" -ne 0 ]]; then
  fail_check "$PREC" "preflight" "hearth-preflight exited $PREC"
fi
if echo "$PREF_OUT" | grep -q 'WARN: macOS Background Items notice visible'; then
  pass_check "permission" "informational Background Items notice (verify continues)"
else
  pass_check "permission" "no blocking permission UI"
fi

# --- telegram probe (no send) ---
if [[ ! -x "$TG_DRIVE" ]]; then
  fail_check 14 "telegram" "tg-drive missing (run build-tg-tools.sh)"
fi
TG_RC=0
TG_OUT="$("$TG_DRIVE" probe 2>&1)" || TG_RC=$?
echo "$TG_OUT" | redact | grep -E '^(VERDICT=|ERR |hearth_in_header=|ax_trusted=)' || true

TG_TMP="$(mktemp)"
printf '%s' "$TG_OUT" >"$TG_TMP"
TG_FAIL="$(python3 -c "
from pathlib import Path
from hearth_daemon.mac_verify_env import check_tg_probe
text = Path('$TG_TMP').read_text(encoding='utf-8')
f = check_tg_probe(text, ${TG_RC})
if f: print(f'{f.exit_code}|{f.reason}')
")"
rm -f "$TG_TMP"

if [[ -n "${TG_FAIL}" ]]; then
  code="${TG_FAIL%%|*}"
  reason="${TG_FAIL#*|}"
  fail_check "$code" "telegram" "$reason"
fi
pass_check "telegram" "Hearth bot chat verified (probe)"

printf 'PREFLIGHT summary: PASS\n'
exit 0