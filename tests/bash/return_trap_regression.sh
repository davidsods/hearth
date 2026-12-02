#!/usr/bin/env bash
# Regression for install-dev.sh: RETURN trap must not leak to caller under set -u.
set -euo pipefail

# Mirrors install-dev.sh helpers (RETURN trap must clear before caller returns).
python_supports_hearth_venv() {
  local tmp
  tmp="$(mktemp -d)"
  trap 'rm -rf "${tmp}"; trap - RETURN' RETURN
  return 0
}

select_python_for_venv() {
  if python_supports_hearth_venv; then
    return 0
  fi
  return 1
}

select_python_for_venv
echo "RETURN trap regression OK"