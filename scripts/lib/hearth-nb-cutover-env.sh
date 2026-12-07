#!/usr/bin/env bash
# Source an Application Support .env without letting it steer hearth-nb cutover.
# The file is sourced in a child process. HEARTH_NB_CUTOVER, HEARTH_NB_TEST_DAEMON,
# and PATH-style variables are dropped there, then the remaining assignments are
# applied here. A .env cannot replace PATH, HOME, or this function's locals, and
# it cannot point `defaults` or Python at something else.
# Other keys (model, data dir, and so on) are kept.
#
# Bash 3.2 compatible (macOS /bin/bash). Not executed directly.
# Keep in sync with the launch wrapper in HearthApp/Hearth/DaemonManager.swift.

# Absolute interpreters only. A sourced .env must not be able to put python3 on PATH.
hearth_nb_absolute_python3() {
  local hint="${1:-}"
  local candidate
  if [[ -n "${hint}" && "${hint}" == /* && -x "${hint}" ]]; then
    printf '%s\n' "${hint}"
    return 0
  fi
  for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    if [[ -x "${candidate}" ]]; then
      printf '%s\n' "${candidate}"
      return 0
    fi
  done
  echo "error: python3 not found at /opt/homebrew/bin/python3, /usr/local/bin/python3, or /usr/bin/python3." >&2
  return 1
}

hearth_nb_cutover_path_vars=(
  PATH
  PYTHONPATH
  PYTHONHOME
  PYTHONEXECUTABLE
  HOME
  DYLD_LIBRARY_PATH
  DYLD_FRAMEWORK_PATH
  DYLD_INSERT_LIBRARIES
  DYLD_FALLBACK_LIBRARY_PATH
  LD_LIBRARY_PATH
  LD_PRELOAD
)

hearth_nb_cutover_skip_key() {
  local key="$1"
  local name
  case "${key}" in
    HEARTH_NB_CUTOVER|HEARTH_NB_TEST_DAEMON|HEARTH_NB_PRODUCTION_TOKEN|HEARTH_LAUNCH_AGENT_LABEL|HEARTH_ALLOWED_TEST_BOT_IDS) return 0 ;;
    *[!A-Za-z0-9_]*|[0-9]*) return 0 ;;
  esac
  for name in "${hearth_nb_cutover_path_vars[@]}"; do
    if [[ "${name}" == "${key}" ]]; then
      return 0
    fi
  done
  return 1
}

hearth_nb_source_dotenv_for_cutover() {
  local env_file="${1:-}"
  local line key saw_ok
  unset HEARTH_NB_CUTOVER
  unset HEARTH_NB_TEST_DAEMON
  if [[ -z "${env_file}" || ! -f "${env_file}" ]]; then
    return 0
  fi

  saw_ok=0
  line=""
  # Child process: the file must not be able to change PATH or locals here.
  # Absolute bash/env so a poisoned PATH cannot substitute them.
  while IFS= read -r line || [[ -n "${line}" ]]; do
    if [[ "${saw_ok}" -eq 0 ]]; then
      [[ "${line}" == "HEARTH_DOTENV_IMPORT_OK=1" ]] || return 1
      saw_ok=1
      continue
    fi
    [[ "${line}" == *=* ]] || continue
    key="${line%%=*}"
    if hearth_nb_cutover_skip_key "${key}"; then
      continue
    fi
    # The value is an assignment (KEY=value), not the name "line".
    # shellcheck disable=SC2163
    export "${line}"
  done < <(/bin/bash -c '
    set -euo pipefail
    set -a
    # shellcheck disable=SC1090
    source "$1"
    set +a
    unset HEARTH_NB_CUTOVER
    unset HEARTH_NB_TEST_DAEMON
    unset HEARTH_NB_PRODUCTION_TOKEN
    unset HEARTH_LAUNCH_AGENT_LABEL
    unset HEARTH_ALLOWED_TEST_BOT_IDS
    shift
    for name in "$@"; do
      unset "${name}"
    done
    printf "%s\n" "HEARTH_DOTENV_IMPORT_OK=1"
    /usr/bin/env
  ' _ "${env_file}" "${hearth_nb_cutover_path_vars[@]}")
  [[ "${saw_ok}" -eq 1 ]] || return 1
  unset HEARTH_NB_CUTOVER
  unset HEARTH_NB_TEST_DAEMON
}
