#!/usr/bin/env bash
# hearth-telegram-e2e.sh "message" [expect-substring]
#
# Repeatable real Telegram end-to-end check for Hearth on the signed-in Mac.
# Uses ~/.hearth/tg-drive to OCR-confirm the open chat is the Hearth bot, send
# a message, then proves a new assistant row in thread_messages.
#
# Never prints the bot token. Never calls getUpdates. Does not edit .env,
# restart the daemon, or type unless probe reports VERDICT=OK.
#
# Exit codes:
#   0 pass
#   2 daemon unstable / missing db, log, or tg-drive
#   4 probe was not VERDICT=OK (nothing sent)
#   5 send did not report SENT
#   6 no new user/assistant row in time
#   7 new Traceback/ERROR in the daemon log after send
#   8 assistant text missing the optional expect-substring
set -euo pipefail

# Case-insensitive substring check for the assistant reply.
# Do not use `grep -q` / `grep -Fqi` here. With `set -o pipefail`, grep -q
# exits at the first hit and the writer gets SIGPIPE (exit 141, or 1 if the
# writer turns that into a broken pipe). The pipeline then looks like a miss
# even when the reply contains the substring — a long weather answer that
# includes "San Francisco" false-FAILs (HEA-102).
e2e_normalize_text() {
  # Fold ASCII case, turn NBSP / narrow spaces into ASCII spaces, collapse
  # whitespace. Punctuation stays: the check is still a substring match.
  printf '%s' "$1" \
    | sed -e $'s/\xc2\xa0/ /g' -e $'s/\xe2\x80\xaf/ /g' -e $'s/\xe2\x80\x89/ /g' \
    | tr 'A-Z' 'a-z' \
    | tr '\n\r\t' '   ' \
    | awk '{ $1 = $1; print }'
}

e2e_reply_contains() {
  local hay needle
  hay=$(e2e_normalize_text "$1")
  needle=$(e2e_normalize_text "$2")
  [ -n "$needle" ] || return 1
  case "$hay" in
    *"$needle"*) return 0 ;;
    *) return 1 ;;
  esac
}

e2e_self_test() {
  local hit long
  hit="The weather in San Francisco tomorrow is 68F."
  e2e_reply_contains "$hit" "San Francisco" || return 1
  e2e_reply_contains "$hit" "san francisco" || return 1
  e2e_reply_contains "$hit" "San  Francisco" || return 1
  e2e_reply_contains "$(printf 'In San\xc2\xa0Francisco bay')" "San Francisco" || return 1
  if e2e_reply_contains "$hit" "Oakland"; then
    return 1
  fi
  # Match on the first line, then a large tail. That is the shape where
  # `grep -q` closes the pipe early and pipefail false-fails.
  long="$(printf 'San Francisco\n'; dd if=/dev/zero bs=600000 count=1 2>/dev/null | tr '\0' 'y')"
  e2e_reply_contains "$long" "San Francisco" || return 1
  if e2e_reply_contains "$long" "Oakland"; then
    return 1
  fi
  echo "self-test ok"
  return 0
}

if [ "${1:-}" = "--self-test" ]; then
  e2e_self_test
  exit $?
fi

MSG="${1:?usage: hearth-telegram-e2e.sh \"message\" [expect-substring]}"
EXPECT="${2:-}"
WAIT="${E2E_WAIT:-120}"
TGDRIVE="${TGDRIVE:-$HOME/.hearth/tg-drive}"
SUP="$HOME/Library/Application Support/Hearth"
DB="$SUP/data/hearth.db"
ERRLOG="$SUP/logs/hearth-daemon.stderr.log"
D="gui/$(id -u)/com.hearth.daemon"

# Export for hearth-mac-verify.sh log assertions after this script returns.
HEARTH_E2E_LOG_OFFSET_FILE="${HEARTH_E2E_LOG_OFFSET_FILE:-}"

redact() { sed -E 's/[0-9]{6,}:[A-Za-z0-9_-]{25,}/<REDACTED>/g'; }
die() { echo "FAIL: $*" | redact; exit "${2:-1}"; }
lp() { launchctl print "$D" 2>/dev/null | awk -v k="$1" '$1==k && $2=="=" {print $3; exit}'; }

echo "=== hearth-telegram-e2e ==="
echo "message: $MSG"
[ -n "$EXPECT" ] && echo "expect: $EXPECT"
echo "wait: ${WAIT}s"

echo "[1] daemon stable (~6s)"
P1=$(lp pid); R1=$(lp runs)
sleep 6
P2=$(lp pid); R2=$(lp runs)
[[ "$P1" =~ ^[0-9]+$ ]] && [ "$P1" = "$P2" ] && [ "$R1" = "$R2" ] \
  || die "daemon not stable (pid '$P1'->'$P2' runs $R1->$R2)" 2
echo "    pid=$P2 runs=$R2"
[ -x "$TGDRIVE" ] || die "tg-drive missing or not executable: $TGDRIVE" 2
[ -f "$DB" ] || die "db missing: $DB" 2
[ -f "$ERRLOG" ] || die "log missing: $ERRLOG" 2

BASE=$(sqlite3 -readonly "$DB" "SELECT COALESCE(MAX(id),0) FROM thread_messages")
[[ "$BASE" =~ ^[0-9]+$ ]] || die "cannot read max thread_messages id: $BASE" 2
echo "    max thread_messages id=$BASE"

echo "[2] tg-drive probe"
PREC=0
PROBE=$("$TGDRIVE" probe 2>&1) || PREC=$?
echo "$PROBE" | redact
echo "$PROBE" | grep -q 'VERDICT=OK' || die "probe not VERDICT=OK (exit $PREC). Not sending." 4

LOG0=$(wc -c < "$ERRLOG" | tr -d ' ')
if [ -n "$HEARTH_E2E_LOG_OFFSET_FILE" ]; then
  printf '%s\n' "$LOG0" >"$HEARTH_E2E_LOG_OFFSET_FILE"
fi
echo "[3] send"
SEC=0
SEND=$("$TGDRIVE" send "$MSG" 2>&1) || SEC=$?
echo "$SEND" | redact
echo "$SEND" | grep -q '^SENT$' || die "tg-drive did not report SENT (exit $SEC). Not waiting for a reply we did not send." 5
echo "    sent at $(date '+%Y-%m-%d %H:%M:%S %Z')"

echo "[4] wait up to ${WAIT}s for new user then assistant rows after id=$BASE"
T0=$(date +%s)
USER_ID=""; ASST_ID=""
while [ $(( $(date +%s) - T0 )) -lt "$WAIT" ]; do
  sleep 3
  if [ -z "$USER_ID" ]; then
    USER_ID=$(sqlite3 -readonly "$DB" "SELECT id FROM thread_messages WHERE id>$BASE AND role='user' ORDER BY id LIMIT 1")
  fi
  if [ -n "$USER_ID" ] && [ -z "$ASST_ID" ]; then
    ASST_ID=$(sqlite3 -readonly "$DB" "SELECT id FROM thread_messages WHERE id>$USER_ID AND role='assistant' ORDER BY id LIMIT 1")
  fi
  [ -n "$ASST_ID" ] && break
done

echo "--- new thread_messages after id=$BASE ---"
sqlite3 -readonly -header -column "$DB" \
  "SELECT id, chat_id, role, content, created_at FROM thread_messages WHERE id>$BASE ORDER BY id" \
  | redact

NEWLOG=$(tail -c +"$((LOG0 + 1))" "$ERRLOG" | redact)
echo "--- new log after send (redacted, getUpdates 200 omitted) ---"
echo "$NEWLOG" | grep -v 'getUpdates "HTTP/1.1 200' | tail -40

P3=$(lp pid); R3=$(lp runs)
echo "daemon after: pid=$P3 runs=$R3 (before pid=$P2 runs=$R2)"

if echo "$NEWLOG" | grep -E 'HTTP Request: GET https?://' | grep -vE '127\.0\.0\.1|localhost|api\.telegram\.org' >/dev/null; then
  echo "FLAG: log shows GET to a website during this turn"
  echo "$NEWLOG" | grep -E 'HTTP Request: GET https?://' | grep -vE '127\.0\.0\.1|localhost|api\.telegram\.org'
fi

[ "$P3" = "$P2" ] && [ "$R3" = "$R2" ] || die "daemon pid/runs changed after send (pid $P2->$P3 runs $R2->$R3)" 2

if echo "$NEWLOG" | grep -Eq 'Traceback|[[:space:]]ERROR[[:space:]]'; then
  echo "$NEWLOG" | grep -E 'Traceback|[[:space:]]ERROR[[:space:]]' | head -20
  die "new Traceback/ERROR in daemon log after send" 7
fi

[ -n "$USER_ID" ] || die "no new user row after id=$BASE within ${WAIT}s" 6
[ -n "$ASST_ID" ] || die "no new assistant row after user id=$USER_ID within ${WAIT}s" 6

ASST_TEXT=$(sqlite3 -readonly "$DB" "SELECT content FROM thread_messages WHERE id=$ASST_ID")
LOW=$(printf '%s\n' "$ASST_TEXT" | tr '[:upper:]' '[:lower:]')
if printf '%s\n' "$LOW" | grep -Eq "web scraper|web page fetcher|don'?t know what model|doesn'?t know what model|do not know what model|i don't know what model"; then
  echo "FLAG: assistant claims it is a web scraper / doesn't know its model"
fi

if [ -n "$EXPECT" ]; then
  if ! e2e_reply_contains "$ASST_TEXT" "$EXPECT"; then
    die "assistant text does not contain expected substring: $EXPECT" 8
  fi
  echo "expect substring matched: $EXPECT"
fi

# Machine-readable footer for hearth-mac-verify summary.
echo "E2E_USER_ID=$USER_ID"
echo "E2E_ASST_ID=$ASST_ID"
echo "RESULT: PASS (assistant id=$ASST_ID after user id=$USER_ID)"
exit 0
