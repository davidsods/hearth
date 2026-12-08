#!/usr/bin/env bash
# mac-verify-preflight.sh — environment checks before hearth-mac-verify (no clicks, no sends).
# Exit: 0 ok, 10 locked, 11 permission, 12 display asleep, 13 battery low, 14 telegram chat, 15 telegram focus.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export PYTHONPATH="${REPO_ROOT}/src:${REPO_ROOT}/hearth-nb-dev/src${PYTHONPATH:+:$PYTHONPATH}"

HEARTH_PREFLIGHT="${HEARTH_PREFLIGHT:-$HOME/.hearth/hearth-preflight}"
TG_DRIVE="${HEARTH_TG_DRIVE:-$HOME/.hearth/tg-drive}"
BATTERY_THRESHOLD="${HEARTH_VERIFY_BATTERY_MIN:-30}"
PREFLIGHT_DRY_RUN="${HEARTH_MAC_VERIFY_PREFLIGHT_DRY_RUN:-0}"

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

# Dry-run skips live Mac checks on every OS. Gating this on "not Darwin"
# made `pytest` on a Mac run pmset / Telegram and fail, while Linux CI passed
# (HEA-102).
if [[ "${PREFLIGHT_DRY_RUN}" == "1" ]]; then
  pass_check "battery" "dry-run"
  pass_check "locked" "dry-run"
  pass_check "display" "dry-run"
  pass_check "permission" "dry-run"
  pass_check "telegram" "dry-run (would open -a Telegram, raise window, and retry probe if off-screen)"
  printf 'PREFLIGHT summary: PASS (dry-run)\n'
  exit 0
fi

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

run_tg_probe() {
  TG_RC=0
  TG_OUT="$("$TG_DRIVE" probe 2>&1)" || TG_RC=$?
}

tg_probe_output_summary() {
  echo "$TG_OUT" | redact | grep -E '^(VERDICT=|ERR |hearth_in_header=|ax_trusted=|cg_window )' || true
}

tg_probe_wants_front_retry() {
  local out_lower
  out_lower="$(printf '%s' "$TG_OUT" | tr '[:upper:]' '[:lower:]')"
  if [[ "${TG_RC}" -eq 10 ]]; then
    return 0
  fi
  if [[ "${TG_RC}" -eq 20 ]]; then
    return 0
  fi
  return 1
}

tg_probe_needs_raise() {
  local out_lower
  out_lower="$(printf '%s' "$TG_OUT" | tr '[:upper:]' '[:lower:]')"
  if [[ "${TG_RC}" -eq 21 ]]; then
    return 0
  fi
  if [[ "${out_lower}" == *"capture-all-black"* || "${out_lower}" == *"ocr-empty-offscreen"* ]]; then
    return 0
  fi
  if [[ "${out_lower}" == *"onscreen=false"* && "${out_lower}" != *"verdict=ok"* ]]; then
    return 0
  fi
  return 1
}

raise_telegram_window_for_probe() {
  osascript -e 'tell application "Telegram" to activate' 2>/dev/null || true
  if [[ -x "$TG_DRIVE" ]]; then
    set +e
    "$TG_DRIVE" raise 2>&1 | redact | grep -E '^(cg_window |ERR )' || true
    set -e
  fi
  sleep 1.5
}

classify_tg_probe_failure() {
  local tg_tmp
  tg_tmp="$(mktemp)"
  printf '%s' "$TG_OUT" >"$tg_tmp"
  python3 -c "
from pathlib import Path
from hearth_daemon.mac_verify_env import check_tg_probe
text = Path('$tg_tmp').read_text(encoding='utf-8')
f = check_tg_probe(text, ${TG_RC})
if f: print(f'{f.exit_code}|{f.reason}')
"
  rm -f "$tg_tmp"
}

run_tg_probe
tg_probe_output_summary

if tg_probe_wants_front_retry; then
  open -a Telegram
  sleep 2
  run_tg_probe
  tg_probe_output_summary
fi

if tg_probe_needs_raise; then
  raise_telegram_window_for_probe
  run_tg_probe
  tg_probe_output_summary
fi

TG_FAIL="$(classify_tg_probe_failure || true)"

if [[ -n "${TG_FAIL}" ]]; then
  code="${TG_FAIL%%|*}"
  reason="${TG_FAIL#*|}"
  fail_check "$code" "telegram" "$reason"
fi
pass_check "telegram" "Hearth bot chat verified (probe)"

printf 'PREFLIGHT summary: PASS\n'
exit 0
