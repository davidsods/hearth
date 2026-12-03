#!/usr/bin/env bash
# Print the menu-bar state Hearth.app would show; supports safe failure simulation for Mac QA.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export PYTHONPATH="${REPO_ROOT}/src${PYTHONPATH:+:$PYTHONPATH}"

HEARTH_APP_SUPPORT="${HEARTH_APP_SUPPORT:-$HOME/Library/Application Support/Hearth}"
VENV_PY="${HEARTH_APP_SUPPORT}/venv/bin/python"
SCENARIO="none"

usage() {
  cat <<'EOF'
Usage: hearth-status-check.sh [--scenario none|ollama-down|model-missing|bad-token|daemon-restarts]

Runs `hearth-daemon --status` and prints state, summary, fix_action, and fix_label.
Simulation overrides affect only this process (never deletes your real model or stored token).

  ollama-down     Points Ollama at a dead port for this run.
  model-missing   Uses HEARTH_OLLAMA_MODEL=hearth-status-check-missing-model.
  bad-token       Uses HEARTH_TELEGRAM_BOT_TOKEN=1:invalid for this run.
  daemon-restarts Prints launchd runs counter; exercise crash loop on Mac separately.

Logs and stdout are scanned so Telegram tokens and chat ids must not appear.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --scenario)
      SCENARIO="${2:?}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ ! -x "$VENV_PY" ]]; then
  echo "status-check: venv missing at ${VENV_PY} — complete Hearth onboarding first" >&2
  exit 1
fi

cd "$HEARTH_APP_SUPPORT"
export HEARTH_DATA_DIR="${HEARTH_DATA_DIR:-${HEARTH_APP_SUPPORT}/data}"

case "$SCENARIO" in
  none) ;;
  ollama-down)
    export HEARTH_OLLAMA_BASE_URL="http://127.0.0.1:9/v1"
    ;;
  model-missing)
    export HEARTH_OLLAMA_MODEL="hearth-status-check-missing-model"
    ;;
  bad-token)
    export HEARTH_TELEGRAM_BOT_TOKEN="1:invalid"
    ;;
  daemon-restarts)
    if command -v launchctl >/dev/null 2>&1; then
      launchctl print "gui/$(id -u)/com.hearth.daemon" 2>/dev/null | rg '^(pid|runs|last exit status) =' || true
    fi
    ;;
  *)
    echo "Unknown scenario: ${SCENARIO}" >&2
    exit 2
    ;;
esac

OUTPUT="$("$VENV_PY" -m hearth_daemon --status 2>&1)" || STATUS=$?
STATUS="${STATUS:-0}"

if echo "$OUTPUT" | rg -q '[0-9]{8,}:[A-Za-z0-9_-]{20,}'; then
  echo "status-check: FAIL — output looks like it contains a Telegram token" >&2
  exit 3
fi
if echo "$OUTPUT" | rg -q 'HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=[0-9]'; then
  echo "status-check: FAIL — output may contain chat id" >&2
  exit 3
fi

if command -v jq >/dev/null 2>&1; then
  echo "$OUTPUT" | jq -r '
    "state=\(.state)",
    "summary=\(.summary)",
    "fix_action=\(.fix_action)",
    "fix_label=\(.fix_label)",
    "crash_loop=\(.crash_loop)"
  '
else
  echo "$OUTPUT"
fi

exit "$STATUS"