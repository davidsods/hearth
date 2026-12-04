#!/usr/bin/env bash
# Resolve the Hearth Application Support venv Python (sourced, not executed).
# Matches hearth-mac-verify.sh: export HEARTH_PYTHON for hearth-eval and daemon CLIs.

hearth_default_app_support() {
  printf '%s' "${HEARTH_APP_SUPPORT:-${HOME}/Library/Application Support/Hearth}"
}

# When found, sets and exports HEARTH_PYTHON. Returns 0 if executable.
hearth_resolve_python() {
  local py sup
  if [[ -n "${HEARTH_PYTHON:-}" ]] && [[ -x "${HEARTH_PYTHON}" ]]; then
    export HEARTH_PYTHON
    return 0
  fi
  sup="$(hearth_default_app_support)"
  py="${sup}/venv/bin/python"
  if [[ -x "${py}" ]]; then
    HEARTH_PYTHON="${py}"
    export HEARTH_PYTHON
    return 0
  fi
  return 1
}

hearth_python_missing_message() {
  printf 'Hearth Python environment not found at %s/venv/bin/python — open Hearth and tap Install & start to finish setup.' \
    "$(hearth_default_app_support)"
}