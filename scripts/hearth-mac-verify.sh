#!/usr/bin/env bash
# hearth-mac-verify.sh — one-shot post-merge Mac verification (eval + Telegram E2E).
#
# Usage: ~/hearth/scripts/hearth-mac-verify.sh [--no-pull] [--repeat N] [--checks-only] [--post-merge]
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
POST_MERGE=0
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
redact() { sed -E 's/[0-9]{6,}:[A-Za-z0-9_-]{25,}/<REDACTED>/g'; }
fail() { local code="$1"; shift; echo "FAIL: $*" | redact >&2; exit "$code"; }
lp() { launchctl print "$D" 2>/dev/null | awk -v k="$1" '$1==k && $2=="=" {print $3; exit}'; }

is_macos() { [ "$(uname -s)" = "Darwin" ]; }

while [ $# -gt 0 ]; do
  case "$1" in
    --no-pull) NO_PULL=1 ;;
    --post-merge) POST_MERGE=1 ;;
    --checks-only) CHECKS_ONLY=1 ;;
    --repeat)
      shift
      EVAL_REPEAT="${1:-}"
      [[ "$EVAL_REPEAT" =~ ^[0-9]+$ ]] && [ "$EVAL_REPEAT" -ge 1 ] \
        || fail 1 "usage: --repeat N (positive integer)"
      ;;
    --help|-h)
      echo "usage: hearth-mac-verify.sh [--no-pull] [--repeat N] [--checks-only] [--post-merge]"
      echo "  --checks-only  preflight + git sync + daemon/Ollama (no eval, no Telegram send)"
      echo "  --post-merge   unattended eval and test-bot smoke on the current checkout"
      exit 0
      ;;
    *) fail 1 "unknown arg: $1 (usage: [--no-pull] [--repeat N] [--checks-only] [--post-merge])" ;;
  esac
  shift
done

if [ "$POST_MERGE" -eq 0 ] && [ -f "$ENV_FILE" ]; then
  ENV_MODEL="$(grep -E '^HEARTH_OLLAMA_MODEL=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"' || true)"
  ENV_CTX="$(grep -E '^HEARTH_OLLAMA_NUM_CTX=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"' || true)"
else
  ENV_MODEL=""; ENV_CTX=""
fi
if [ "$POST_MERGE" -eq 1 ] && [ "$CHECKS_ONLY" -eq 1 ]; then
  fail 1 "--post-merge requires full verification"
fi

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

print_eval_table() {
  echo "    --- $1 (per case) ---"
  awk -F '\t' '$1 ~ /^(PASS|FAIL|FLAKY)$/ {print "    " $0}' "$2"
}

run_evals() {
  local eval_default eval_fixture default_rc fixture_rc default_sum fixture_sum flaky=0
  # ----- step 4: eval -----
  echo ""
  echo "[4] hearth-eval (local Ollama, repeat=$EVAL_REPEAT)"
  export HEARTH_PYTHON="$PY"
  if [ "$EVAL_REPEAT" -gt 1 ]; then
    set -- --repeat "$EVAL_REPEAT"
  fi
  eval_default="$(mktemp)"
  eval_fixture="$(mktemp)"
  set +e
  (cd "$REPO" && "$REPO/scripts/hearth-eval.sh" "$@") 2>&1 | redact | tee "$eval_default"
  default_rc=${PIPESTATUS[0]}
  (cd "$REPO" && "$REPO/scripts/hearth-eval.sh" --with-history-from-fixture "$@") 2>&1 | redact | tee "$eval_fixture"
  fixture_rc=${PIPESTATUS[0]}
  set -e
  default_sum=$(grep -E '^[0-9]+/[0-9]+ passed' "$eval_default" | tail -1 || true)
  fixture_sum=$(grep -E '^[0-9]+/[0-9]+ passed' "$eval_fixture" | tail -1 || true)
  echo "    eval default: ${default_sum:-ok}"
  print_eval_table "default" "$eval_default"
  echo "    eval fixture: ${fixture_sum:-ok}"
  print_eval_table "fixture" "$eval_fixture"
  if [ "$EVAL_REPEAT" -gt 1 ] && grep -q $'^FLAKY\t' "$eval_default" "$eval_fixture"; then
    flaky=1
  fi
  rm -f "$eval_default" "$eval_fixture"
  [ "$default_rc" -eq 0 ] || fail 40 "hearth-eval default suite failed (exit $default_rc) $default_sum"
  [ "$fixture_rc" -eq 0 ] || fail 41 "hearth-eval --with-history-from-fixture failed (exit $fixture_rc) $fixture_sum"
  [ "$flaky" -eq 0 ] || fail 40 "eval flaky case(s) with repeat=$EVAL_REPEAT (need ${EVAL_REPEAT}/${EVAL_REPEAT})"
}

if [ "$POST_MERGE" -eq 1 ]; then
  is_macos || fail 1 "hearth-mac-verify requires macOS (Darwin)"
  hearth_resolve_python || fail 30 "$(hearth_python_missing_message)"
  PY="$HEARTH_PYTHON"
  sha="$(git -C "$REPO" rev-parse HEAD)" || fail 20 "cannot resolve the checked-out commit"
  echo "    HEAD=$sha"
  run_evals
  echo ""
  echo "[5] Telegram test-bot smoke"
  pool="$HOME/hearth-workers/rtpool/rtpool.py"
  pool_repo="$HOME/hearth-workers/claude"
  target="mac-verify-$sha"
  model="qwen4:35b-a3b"
  [ -f "$pool" ] || fail 50 "Telegram test-bot pool is missing"
  # The pool builds the requested commit from its own checkout.
  if ! git -C "$pool_repo" cat-file -e "$sha^{commit}" 2>/dev/null; then
    git -C "$pool_repo" fetch -q --no-write-fetch-head "$REPO" "$sha" \
      || fail 50 "could not make the verified commit available to the test-bot pool"
  fi
  "$PY" "$pool" enqueue --source targeted --sha "$sha" --suites smoke \
    --models "$model" --flags HEARTH_NB_EXPLICIT_WEB_SEARCH_ENABLED=0 \
    --target-id "$target" --kick >/dev/null 2>&1 \
    || fail 50 "could not start Telegram test-bot smoke"
  # The pool's wait command exits successfully for completed failures too.
  if ! result="$("$PY" "$pool" wait --target "$target" --timeout 900 2>/dev/null)" \
    || ! printf '%s\n' "$result" | "$PY" -c '
import json
import sys

report = json.load(sys.stdin)
target = report["target"]
passed = (target["sha"] == sys.argv[1] and target["status"] == "done"
          and report["results"].get("smoke@" + sys.argv[2]) == "PASS")
sys.exit(0 if passed else 1)
' "$sha" "$model" 2>/dev/null; then
    fail 50 "Telegram test-bot smoke did not pass; see test-bot pool target $target"
  fi
  echo "    telegram test-bot smoke: PASS"
  echo "RESULT: PASS"
  exit 0
fi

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

run_evals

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
