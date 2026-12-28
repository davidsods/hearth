#!/usr/bin/env bash
# post-merge-verify.sh — on new origin/main commits: ff-only pull, then hearth-mac-verify --no-pull --post-merge.
# Also imports eval jobs from origin/eval-inbox (HEA-84) and drains the local SQLite
# queue one job at a time. Cloud agents publish to that ref; this poller does not use SSH.
#
# Intended for David's Mac (launchd every 15m). No gh CLI. Never reads or writes .env.
# Does not call Telegram APIs itself (verify step may on macOS only).
#
# Usage: ~/hearth/scripts/post-merge-verify.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/install-receipt.sh disable=SC1091
source "$SCRIPT_DIR/lib/install-receipt.sh"
# shellcheck source=lib/hearth-python.sh disable=SC1091
source "$SCRIPT_DIR/lib/hearth-python.sh"
REPO="${HEARTH_REPO:-$HOME/hearth}"
STATE_DIR="${HEARTH_STATE_DIR:-$HOME/.hearth}"
LOG_FILE="${HEARTH_POST_MERGE_LOG:-$STATE_DIR/post-merge-verify.log}"
VERIFY_SCRIPT="${HEARTH_MAC_VERIFY_SCRIPT:-$SCRIPT_DIR/hearth-mac-verify.sh}"
GIT_REMOTE="${HEARTH_POST_MERGE_GIT_REMOTE:-origin}"
GIT_BRANCH="${HEARTH_POST_MERGE_GIT_BRANCH:-main}"

redact() { sed -E 's/[0-9]{6,}:[A-Za-z0-9_-]{25,}/<REDACTED>/g'; }

append_log() {
  mkdir -p "$STATE_DIR"
  # shellcheck disable=SC2129
  printf '%s\n' "$1" | redact >>"$LOG_FILE"
}

ts_utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# Import eval-inbox jobs and run the SQLite queue one job at a time.
# fetch_inbox=0 skips the network fetch (dirty tree). Never invokes hearth-eval
# itself; the Python worker calls scripts/hearth-eval.sh and checks pgrep first.
run_eval_queue() {
  local fetch_inbox py queue_out rc
  fetch_inbox="${1:-1}"
  hearth_resolve_python || true
  py="${HEARTH_PYTHON:-}"
  if [ -z "$py" ] && [ -x "${REPO}/.venv/bin/python" ]; then
    py="${REPO}/.venv/bin/python"
  fi
  if [ -z "$py" ]; then
    py="$(command -v python3 || true)"
  fi
  if [ -z "$py" ]; then
    append_log "QUEUE_SKIP $(ts_utc) python3 not found"
    return 0
  fi
  export PYTHONPATH="${REPO}/src:${REPO}/hearth-nb-dev/src${PYTHONPATH:+:$PYTHONPATH}"
  export HEARTH_REPO="$REPO"
  export HEARTH_STATE_DIR="$STATE_DIR"
  if ! "$py" -c 'import hearth_daemon.eval.queue_cli' >/dev/null 2>&1; then
    append_log "QUEUE_SKIP $(ts_utc) eval queue module unavailable"
    return 0
  fi
  if [ "$fetch_inbox" = "1" ]; then
    if ! git -C "$REPO" fetch -q "$GIT_REMOTE" \
      "+refs/heads/eval-inbox:refs/remotes/${GIT_REMOTE}/eval-inbox"; then
      append_log "QUEUE_INBOX $(ts_utc) no ${GIT_REMOTE}/eval-inbox ref"
    fi
  fi
  set +e
  queue_out="$("$py" -m hearth_daemon.eval.queue_cli work --import-inbox --no-fetch 2>&1)"
  rc=$?
  set -e
  if [ "$rc" -ne 0 ]; then
    append_log "QUEUE_ERROR $(ts_utc) work_exit=$rc"
  fi
  printf '%s\n' "$queue_out" | while IFS= read -r line; do
    case "$line" in
      QUEUE\ *)
        append_log "$line"
        ;;
    esac
  done
  return 0
}

# Ignore installer-written untracked marker; real tracked or other untracked changes stay dirty.
repo_has_blocking_local_changes() {
  local line status path
  while IFS= read -r line; do
    [ -z "$line" ] && continue
    status="${line:0:2}"
    path="${line:3}"
    if [ "$status" = "??" ] && [ "$path" = "$HEARTH_INSTALLER_MARKER" ]; then
      continue
    fi
    return 0
  done < <(git -C "$REPO" status --porcelain)
  return 1
}

if [ ! -d "$REPO/.git" ]; then
  append_log "ERROR $(ts_utc) repo missing or not a git checkout: $REPO"
  exit 1
fi

if repo_has_blocking_local_changes; then
  append_log "DIRTY $(ts_utc) local changes present; skipping fetch, pull, and verify"
  run_eval_queue 0
  exit 2
fi

if ! git -C "$REPO" fetch -q "$GIT_REMOTE" "$GIT_BRANCH"; then
  append_log "ERROR $(ts_utc) git fetch $GIT_REMOTE $GIT_BRANCH failed"
  exit 1
fi

local_sha="$(git -C "$REPO" rev-parse HEAD)"
remote_ref="${GIT_REMOTE}/${GIT_BRANCH}"
remote_sha="$(git -C "$REPO" rev-parse "$remote_ref")"

if [ "$local_sha" = "$remote_sha" ]; then
  append_log "UPTODATE $(ts_utc) $local_sha"
  run_eval_queue 1
  exit 0
fi

if ! git -C "$REPO" pull --ff-only "$GIT_REMOTE" "$GIT_BRANCH"; then
  append_log "FAIL $(ts_utc) $remote_sha git pull --ff-only failed"
  exit 1
fi

head_sha="$(git -C "$REPO" rev-parse HEAD)"
stamp="$(ts_utc)"

if [ "$(uname -s)" != "Darwin" ]; then
  append_log "SKIP $stamp $head_sha verify requires macOS"
  run_eval_queue 1
  exit 0
fi

if [ ! -f "$VERIFY_SCRIPT" ]; then
  append_log "FAIL $stamp $head_sha missing verify script: $VERIFY_SCRIPT"
  run_eval_queue 1
  exit 1
fi

set +e
# stdout/stderr only to console (launchd captures); summary line goes to log file.
HEARTH_REPO="$REPO" bash "$VERIFY_SCRIPT" --no-pull --post-merge 2>&1 | redact
verify_rc=${PIPESTATUS[0]}
set -e

if [ "$verify_rc" -eq 0 ]; then
  append_log "PASS $stamp $head_sha"
else
  append_log "FAIL $stamp $head_sha verify_exit=$verify_rc"
fi
run_eval_queue 1
exit "$verify_rc"
