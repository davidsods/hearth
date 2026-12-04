#!/usr/bin/env bash
# Ubuntu-safe check that release packaging ships NOTICE inside Hearth.app (no macOS build).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PACKAGER="${REPO_ROOT}/scripts/package-bundled-daemon.sh"
NOTICE="${REPO_ROOT}/NOTICE"

if [[ ! -s "${NOTICE}" ]]; then
  echo "error: root NOTICE file missing or empty" >&2
  exit 1
fi

if ! grep -Fq 'Contents/Resources/NOTICE' "${PACKAGER}"; then
  echo "error: ${PACKAGER} must copy NOTICE into Contents/Resources/" >&2
  exit 1
fi

# Confirm the script references the repository NOTICE path (not a stale copy).
if ! grep -Fq '"${REPO_ROOT}/NOTICE"' "${PACKAGER}" && ! grep -Fq "\${REPO_ROOT}/NOTICE" "${PACKAGER}"; then
  echo "error: ${PACKAGER} must copy from \${REPO_ROOT}/NOTICE" >&2
  exit 1
fi

echo "NOTICE packaging inputs OK (full bundle check runs on macOS build job)."