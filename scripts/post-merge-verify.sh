#!/usr/bin/env bash
# post-merge-verify.sh — on new origin/main commits: ff-only pull, then hearth-mac-verify --no-pull.
#
# Intended for David's Mac (launchd every 15m). No gh CLI. Never reads or writes .env.
# Does not call Telegram APIs itself (verify step may on macOS only).
#
# Usage: ~/hearth/scripts/post-merge-verify.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/install-receipt.sh disable=SC1091
source "$SCRIPT_DIR/lib/install-receipt.sh"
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
  exit 0
fi

if [ ! -f "$VERIFY_SCRIPT" ]; then
  append_log "FAIL $stamp $head_sha missing verify script: $VERIFY_SCRIPT"
  exit 1
fi

set +e
# stdout/stderr only to console (launchd captures); summary line goes to log file.
bash "$VERIFY_SCRIPT" --no-pull 2>&1 | redact
verify_rc=${PIPESTATUS[0]}
set -e

if [ "$verify_rc" -eq 0 ]; then
  append_log "PASS $stamp $head_sha"
else
  append_log "FAIL $stamp $head_sha verify_exit=$verify_rc"
fi
exit "$verify_rc"