#!/usr/bin/env bash
# hearth-mac-verify.sh — one-shot post-merge Mac verification (eval + Telegram E2E).
#
# Usage: ~/hearth/scripts/hearth-mac-verify.sh [--no-pull] [--repeat N] [--checks-only]
# Exit codes: 10 locked, 11 permission UI, 12 display asleep, 13 battery low,
#   14 telegram chat, 15 telegram focus, 16 tg-tool build, 20 git, 30 daemon/ollama, 40 eval,
#   41 eval fixture, 50 telegram, 51 telegram log policy, 52 telegram model turn.
#
# Never prints the Telegram bot token. Does not call getUpdates or open System Settings.
set -euo pipefail

VERIFY_PID=$$
VERIFY_START=$(date +%s)
NO_PULL=0
EVAL_REPEAT=1
CHECKS_ONLY=0
CAFF_PID=""
VERIFY_CAFF_PID=""

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/hearth-python.sh disable=SC1091
source "$SCRIPT_DIR/lib/hearth-python.sh"
REPO="${HEARTH_REPO:-$HOME/hearth}"
SUP="$(hearth_default_app_support)"
ERRLOG="$SUP/logs/hearth-daemon.stderr.log"
D="gui/$(id -u)/com.hearth.daemon"
ENV_FILE="$SUP/.env"
if [ -f "$ENV_FILE" ]; then
  ENV_MODEL="$(grep -E '^HEARTH_OLLAMA_MODEL=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"' || true)"
  ENV_CTX="$(grep -E '^HEARTH_OLLAMA_NUM_CTX=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"' || true)"
else
  ENV_MODEL=""; ENV_CTX=""
fi
redact() { sed -E 's/[0-9]{6,}:[A-Za-z0-9_-]{25,}/<REDACTED>/g'; }
fail() { local code="$1"; shift; echo "FAIL: $*" | redact >&2; exit "$code"; }
lp() { launchctl print "$D" 2>/dev/null | awk -v k="$1" '$1==k && $2=="=" {print $3; exit}'; }

is_macos() { [ "$(uname -s)" = "Darwin" ]; }

while [ $# -gt 0 ]; do
  case "$1" in
    --no-pull) NO_PULL=1 ;;
    --checks-only) CHECKS_ONLY=1 ;;
    --repeat)
      shift
      EVAL_REPEAT="${1:-}"
      [[ "$EVAL_REPEAT" =~ ^[0-9]+$ ]] && [ "$EVAL_REPEAT" -ge 1 ] \
        || fail 1 "usage: --repeat N (positive integer)"
      ;;
    --help|-h)
      echo "usage: hearth-mac-verify.sh [--no-pull] [--repeat N] [--checks-only]"
      echo "  --checks-only  preflight + git sync + daemon/Ollama (no eval, no Telegram send)"
      exit 0
      ;;
    *) fail 1 "unknown arg: $1 (usage: [--no-pull] [--repeat N] [--checks-only])" ;;
  esac
  shift
done

stop_keep_awake() {
  if [ -n "${CAFF_PID}" ]; then
    VERIFY_CAFF_PID="$CAFF_PID"
    kill "$CAFF_PID" 2>/dev/null || true
    wait "$CAFF_PID" 2>/dev/null || true
    CAFF_PID=""
  fi
}

assert_caffeinate_cleared() {
  local pid="${VERIFY_CAFF_PID:-}"
  if [ -z "$pid" ]; then
    return
  fi
  if kill -0 "$pid" 2>/dev/null; then
    echo "WARN: verify caffeinate helper still running (pid $pid)" >&2
    return
  fi
  if pmset -g assertions 2>/dev/null | grep -q "pid ${pid}(caffeinate)"; then
    echo "WARN: pmset still shows assertion for verify caffeinate pid ${pid}" >&2
    pmset -g assertions 2>/dev/null | grep "pid ${pid}(caffeinate)" | sed 's/^/    /' >&2 || true
  else
    echo "    keep-awake: verify caffeinate pid ${pid} cleared"
  fi
}

on_verify_exit() {
  stop_keep_awake
  assert_caffeinate_cleared
}
trap on_verify_exit EXIT

start_keep_awake() {
  caffeinate -u -d -i -w "$VERIFY_PID" &
  CAFF_PID=$!
  sleep 0.3
  echo "    keep-awake: caffeinate -u -d -i -w $VERIFY_PID (helper pid $CAFF_PID)"
  echo "    pmset caffeinate assertions (verify helper pid $CAFF_PID):"
  pmset -g assertions 2>/dev/null | grep "pid ${CAFF_PID}(caffeinate)" | sed 's/^/      /' \
    || echo "      (no assertion line for pid ${CAFF_PID} yet)"
}

echo "=== hearth-mac-verify ==="
echo "started: $(date '+%Y-%m-%d %H:%M:%S %Z')"

# ----- step 0: build tg tools -----
if is_macos; then
  set +e
  bash "$SCRIPT_DIR/lib/build-tg-tools.sh"
  TG_BUILD_RC=$?
  set -e
  if [ "$TG_BUILD_RC" -ne 0 ]; then
    fail 16 "FAIL: preflight tg-tool build failed (swiftc exit $TG_BUILD_RC); fix scripts/tg/*.swift and re-run"
  fi
else
  fail 1 "hearth-mac-verify requires macOS (Darwin)"
fi

start_keep_awake

# ----- step 1: preflight -----
echo ""
echo "[1] preflight (locked / display / battery / permissions / Telegram probe — no send)"
PREC=0
set +e
bash "$SCRIPT_DIR/mac-verify-preflight.sh" 2>&1 | redact
PREC=${PIPESTATUS[0]}
set -e
if [ "$PREC" -ne 0 ]; then
  fail "$PREC" "preflight failed (exit $PREC); see PREFLIGHT lines above"
fi
echo "    PREFLIGHT=OK"

# ----- step 2: git pull -----
echo ""
echo "[2] git sync"
if [ "$NO_PULL" -eq 0 ]; then
  [ -d "$REPO/.git" ] || fail 20 "repo missing: $REPO"
  if ! git -C "$REPO" pull --ff-only origin main; then
    fail 20 "git pull --ff-only failed in $REPO"
  fi
else
  echo "    skipped (--no-pull)"
fi
HEAD_SHORT=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo "?")
echo "    HEAD=$HEAD_SHORT"

# ----- step 3: daemon + Ollama -----
echo ""
echo "[3] LaunchAgent sync + daemon kickstart + Ollama"
hearth_resolve_python || fail 30 "$(hearth_python_missing_message)"
PY="${HEARTH_PYTHON}"
if ! bash "$SCRIPT_DIR/hearth-sync-launch-agent.sh"; then
  fail 30 "LaunchAgent sync failed (see launch-agent-sync output)"
fi
WRAPPER="$SUP/bin/hearth-daemon-launch"
LA_PROG="$(launchctl print "$D" 2>/dev/null | awk -F' = ' '{k=$1; gsub(/^[ \t]+/, "", k)} k=="program" {print $2; exit}')"
if [ -z "$LA_PROG" ] || [ "$LA_PROG" != "$WRAPPER" ]; then
  fail 30 "LaunchAgent program must be hearth-daemon-launch (got: ${LA_PROG:-missing})"
fi
echo "    LaunchAgent program=$LA_PROG"
launchctl kickstart -k "$D" 2>/dev/null || fail 30 "launchctl kickstart failed for $D"
P1=$(lp pid); R1=$(lp runs)
sleep 6
P2=$(lp pid); R2=$(lp runs)
[[ "$P1" =~ ^[0-9]+$ ]] && [ "$P1" = "$P2" ] && [ "$R1" = "$R2" ] \
  || fail 30 "daemon not stable after kickstart (pid '$P1'->'$P2' runs $R1->$R2)"
echo "    daemon pid=$P2 runs=$R2"
OLLAMA_OK=0
for _ in $(seq 1 15); do
  if curl -sf -m 5 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    OLLAMA_OK=1
    break
  fi
  sleep 2
done
[ "$OLLAMA_OK" -eq 1 ] || fail 30 "Ollama /api/tags not healthy on 127.0.0.1:11434"
echo "    Ollama /api/tags OK"
MEM_GB=0
if is_macos; then
  MEM_GB="$(sysctl -n hw.memsize 2>/dev/null | awk '{print int($1/1024/1024/1024)}' || echo 0)"
fi
DEFAULT_MODEL="nanbeige/Nanbeige4.3-3B:q6_k"
if [ "${MEM_GB:-0}" -ge 48 ]; then
  DEFAULT_MODEL="qwen4:35b-a3b"
fi
EXPECT_MODEL="${HEARTH_EXPECT_MODEL:-${HEARTH_OLLAMA_MODEL:-${ENV_MODEL:-${HEARTH_OLLAMA_BASE_MODEL:-$DEFAULT_MODEL}}}}"
OLLAMA_CTX=""
if command -v ollama >/dev/null 2>&1; then
  OLLAMA_CTX="$(ollama show "$EXPECT_MODEL" --modelfile 2>/dev/null | awk '/^[Pp][Aa][Rr][Aa][Mm][Ee][Tt][Ee][Rr] num_ctx/{print $3; exit}' || true)"
fi
if [ -z "$OLLAMA_CTX" ] && [ -n "${ENV_CTX:-}" ]; then
  OLLAMA_CTX="$ENV_CTX"
fi
echo "    Ollama model=$EXPECT_MODEL modelfile_num_ctx=${OLLAMA_CTX:-unknown} ram_gib=${MEM_GB}"
if [ -n "$OLLAMA_CTX" ]; then
  if [ "$MEM_GB" -ge 16 ] && [ "$OLLAMA_CTX" -le 4096 ]; then
    fail 30 "Ollama num_ctx is still 4096 on a ${MEM_GB}GiB Mac (expected tier >4096). Re-run install or: python -m hearth_daemon.ollama_context ensure"
  fi
fi
if command -v ollama >/dev/null 2>&1; then
  O_PS="$(ollama ps 2>/dev/null | tail -n +2 || true)"
  if [ -n "$O_PS" ]; then
    echo "    ollama ps:"
    echo "$O_PS" | sed 's/^/      /'
  else
    echo "    ollama ps: (no loaded models — context applies on next chat)"
  fi
fi

if [ "$CHECKS_ONLY" -eq 1 ]; then
  WALL=$(( $(date +%s) - VERIFY_START ))
  echo ""
  echo "=== hearth-mac-verify SUMMARY (checks-only) ==="
  echo "HEAD=$HEAD_SHORT"
  echo "preflight: PASS | daemon: PASS | ollama: PASS"
  echo "wall_seconds=$WALL"
  echo "RESULT: PASS"
  exit 0
fi

# ----- step 4: eval -----
echo ""
echo "[4] hearth-eval (local Ollama, repeat=$EVAL_REPEAT)"
export HEARTH_PYTHON="$PY"
EVAL_ARGS=()
[ "$EVAL_REPEAT" -gt 1 ] && EVAL_ARGS+=(--repeat "$EVAL_REPEAT")
EVAL1_OUT="$(mktemp)"
EVAL2_OUT="$(mktemp)"
set +e
(cd "$REPO" && "$REPO/scripts/hearth-eval.sh" "${EVAL_ARGS[@]}") 2>&1 | tee "$EVAL1_OUT"
EVAL1_RC=${PIPESTATUS[0]}
(cd "$REPO" && "$REPO/scripts/hearth-eval.sh" --with-history-from-fixture "${EVAL_ARGS[@]}") 2>&1 | tee "$EVAL2_OUT"
EVAL2_RC=${PIPESTATUS[0]}
set -e
EVAL1_SUM=$(grep -E '^[0-9]+/[0-9]+ passed' "$EVAL1_OUT" | tail -1 || true)
EVAL2_SUM=$(grep -E '^[0-9]+/[0-9]+ passed' "$EVAL2_OUT" | tail -1 || true)
print_eval_table() {
  local label="$1"
  local f="$2"
  echo "    --- $label (per case) ---"
  grep -E '^(PASS|FAIL|FLAKY)\t' "$f" | while IFS= read -r line; do
    echo "    $line"
  done
}
[ "$EVAL1_RC" -eq 0 ] || fail 40 "hearth-eval default suite failed (exit $EVAL1_RC) $EVAL1_SUM"
[ "$EVAL2_RC" -eq 0 ] || fail 41 "hearth-eval --with-history-from-fixture failed (exit $EVAL2_RC) $EVAL2_SUM"
echo "    eval default: ${EVAL1_SUM:-ok}"
print_eval_table "default" "$EVAL1_OUT"
echo "    eval fixture: ${EVAL2_SUM:-ok}"
print_eval_table "fixture" "$EVAL2_OUT"
if [ "$EVAL_REPEAT" -gt 1 ]; then
  if grep -qE '^FLAKY\t' "$EVAL1_OUT" "$EVAL2_OUT"; then
    fail 40 "eval flaky case(s) with repeat=$EVAL_REPEAT (need ${EVAL_REPEAT}/${EVAL_REPEAT})"
  fi
fi
rm -f "$EVAL1_OUT" "$EVAL2_OUT"

assert_turn_log() {
  local label="$1"
  local chunk="$2"
  if ! printf '%s\n' "$chunk" | grep -q 'tool_profile=none'; then
    fail 51 "[$label] daemon log missing tool_profile=none"
  fi
  if ! printf '%s\n' "$chunk" | grep -q 'tools=0'; then
    fail 51 "[$label] daemon log missing tools=0"
  fi
  local posts
  posts=$(printf '%s\n' "$chunk" | grep -cE 'POST.*/v1/chat/completions' || true)
  if [ "$posts" -ne 1 ]; then
    fail 51 "[$label] expected exactly 1 POST /v1/chat/completions in new log (saw $posts)"
  fi
  if printf '%s\n' "$chunk" | grep -E 'HTTP Request: GET https?://' | grep -vE '127\.0\.0\.1|localhost|api\.telegram\.org' | grep -q .; then
    fail 51 "[$label] unexpected HTTP GET to non-localhost (not api.telegram.org)"
  fi
}

run_tg_turn() {
  local label="$1"
  local msg="$2"
  local expect="$3"
  local fail_code="$4"
  [ -f "$ERRLOG" ] || fail "$fail_code" "daemon log missing: $ERRLOG"
  local log0
  log0=$(wc -c < "$ERRLOG" | tr -d ' ')
  local outf
  outf="$(mktemp)"
  set +e
  "$SCRIPT_DIR/hearth-telegram-e2e.sh" "$msg" "$expect" 2>&1 | tee "$outf"
  local rc=${PIPESTATUS[0]}
  set -e
  [ "$rc" -eq 0 ] || fail "$fail_code" "$label telegram E2E failed (exit $rc)"
  local user_id asst_id
  user_id=$(grep '^E2E_USER_ID=' "$outf" | tail -1 | cut -d= -f2-)
  asst_id=$(grep '^E2E_ASST_ID=' "$outf" | tail -1 | cut -d= -f2-)
  rm -f "$outf"
  local chunk
  chunk=$(tail -c +"$((log0 + 1))" "$ERRLOG" | redact)
  assert_turn_log "$label" "$chunk"
  TG_USER_ID="$user_id"
  TG_ASST_ID="$asst_id"
  TG_TURN_LABEL="$label"
}

# ----- step 5: Telegram -----
echo ""
echo "[5] Telegram round trips"
E2E_TOKEN="hearth-e2e-$(date +%s)"
run_tg_turn "exact-reply" "Reply with exactly: $E2E_TOKEN" "$E2E_TOKEN" 50
EXACT_USER="$TG_USER_ID"
EXACT_ASST="$TG_ASST_ID"
echo "    exact-reply PASS user_id=$EXACT_USER asst_id=$EXACT_ASST"

run_tg_turn "what-model" "What model are you running?" "$EXPECT_MODEL" 52
MODEL_USER="$TG_USER_ID"
MODEL_ASST="$TG_ASST_ID"
echo "    what-model PASS user_id=$MODEL_USER asst_id=$MODEL_ASST"

# ----- summary -----
WALL=$(( $(date +%s) - VERIFY_START ))
echo ""
echo "=== hearth-mac-verify SUMMARY ==="
echo "HEAD=$HEAD_SHORT"
echo "eval: default PASS | fixture PASS"
echo "telegram exact-reply: PASS (user=$EXACT_USER assistant=$EXACT_ASST)"
echo "telegram what-model: PASS (user=$MODEL_USER assistant=$MODEL_ASST)"
echo "wall_seconds=$WALL"
echo "RESULT: PASS"
exit 0
