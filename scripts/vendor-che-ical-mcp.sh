#!/usr/bin/env bash
# Vendor PsychQuant/che-ical-mcp at a pinned commit for macOS Reminders/EventKit MCP.
set -euo pipefail

PIN_COMMIT="${CHE_ICAL_MCP_COMMIT:-HEAD}"
DEST="${1:-vendor/che-ical-mcp}"

if [[ -d "$DEST/.git" ]]; then
  echo "Already vendored at $DEST"
  exit 0
fi

mkdir -p "$(dirname "$DEST")"
git clone --depth 1 https://github.com/PsychQuant/che-ical-mcp.git "$DEST"
(
  cd "$DEST"
  git fetch --depth 1 origin "$PIN_COMMIT" 2>/dev/null || true
  git checkout "$PIN_COMMIT" 2>/dev/null || git checkout main
  echo "che-ical-mcp at $(git rev-parse HEAD)" > VENDOR_REV
)

echo "Vendored che-ical-mcp into $DEST (MIT). Build on macOS with: swift build -c release"