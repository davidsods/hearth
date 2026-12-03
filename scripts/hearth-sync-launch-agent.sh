#!/usr/bin/env bash
# Align LaunchAgent plist with hearth-daemon-launch wrapper (matches Hearth.app DaemonManager).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export PYTHONPATH="${REPO_ROOT}/src${PYTHONPATH:+:$PYTHONPATH}"

HEARTH_APP_SUPPORT="${HEARTH_APP_SUPPORT:-$HOME/Library/Application Support/Hearth}"
HEARTH_SYNC_LAUNCH_AGENT_LOAD="${HEARTH_SYNC_LAUNCH_AGENT_LOAD:-1}"

load_flag="--no-load"
if [[ "${HEARTH_SYNC_LAUNCH_AGENT_LOAD}" == "1" ]]; then
  load_flag="--load"
fi

python3 -m hearth_daemon.launch_agent_sync "$load_flag" --app-support "$HEARTH_APP_SUPPORT"