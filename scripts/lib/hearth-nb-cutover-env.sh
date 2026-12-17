#!/usr/bin/env bash
# Read an Application Support .env without executing it.
# Only literal KEY=value lines are accepted. Comments and blank lines are
# skipped. Command substitution, backticks, and other shell syntax are
# rejected and nothing from the file is exported. Cutover keys, PATH-style
# names, proxy and certificate overrides, and names this filter uses itself
# are dropped. A .env cannot replace PATH, HOME, DYLD_*, or this function's
# locals, and it cannot point `defaults` or Python at something else.
# Other literal keys (model, data dir, and so on) are kept.
#
# Bash 3.2 compatible (macOS /bin/bash). Not executed directly.
# Keep in sync with the launch wrapper in HearthApp/Hearth/DaemonManager.swift.
# hearth-nb requires Python >=3.11,<3.15 (hearth-nb/pyproject.toml).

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

# Picks a bootstrap interpreter when .python-for-venv is missing or out of range.
hearth_nb_resolve_guard_python() {
  local app_support="$1"
  local hint_file="${app_support}/.python-for-venv"
  local hint="" py ver minor cand cmd

  if [[ -f "${hint_file}" ]]; then
    hint="$(tr -d '[:space:]' < "${hint_file}")"
    if [[ -n "${hint}" && "${hint}" == /* && -x "${hint}" ]]; then
      ver="$("${hint}" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || ver=""
      if hearth_nb_version_in_range "${ver}"; then
        printf '%s\n' "${hint}"
        return 0
      fi
    fi
  fi

  for minor in 14 13 12 11; do
    for cand in \
      "/opt/homebrew/bin/python3.${minor}" \
      "/usr/local/bin/python3.${minor}"; do
      [[ -x "${cand}" ]] || continue
      ver="$("${cand}" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || continue
      if hearth_nb_version_in_range "${ver}"; then
        printf '%s\n' "${cand}"
        return 0
      fi
    done
    cmd="$(command -v "python3.${minor}" 2>/dev/null || true)"
    if [[ -n "${cmd}" && -x "${cmd}" ]]; then
      ver="$("${cmd}" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || ver=""
      if hearth_nb_version_in_range "${ver}"; then
        printf '%s\n' "${cmd}"
        return 0
      fi
    fi
  done

  py="$(hearth_nb_absolute_python3 "")" || return 1
  ver="$("${py}" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || ver=""
  if hearth_nb_version_in_range "${ver}"; then
    printf '%s\n' "${py}"
    return 0
  fi
  echo "error: hearth-nb needs Python >=3.11 and <3.15; no suitable interpreter found." >&2
  return 1
}

# major.minor from an interpreter. Empty or non-numeric is out of range.
hearth_nb_version_in_range() {
  local ver="${1:-}"
  local major minor
  major="${ver%%.*}"
  minor="${ver#*.}"
  case "${major}" in
    ''|*[!0-9]*) return 1 ;;
  esac
  case "${minor}" in
    ''|*[!0-9]*) return 1 ;;
  esac
  [[ "${major}" -eq 3 && "${minor}" -ge 11 && "${minor}" -lt 15 ]]
}

hearth_nb_require_python_in_range() {
  local py="$1"
  local ver
  ver="$("${py}" -c 'import sys; print("%d.%d" % sys.version_info[:2])')" || {
    echo "error: could not read the Python version of ${py}." >&2
    return 1
  }
  if ! hearth_nb_version_in_range "${ver}"; then
    echo "error: hearth-nb needs Python >=3.11 and <3.15; ${py} is ${ver}." >&2
    return 1
  fi
}

# Hard-coded names. A .env must not be able to replace a list this function
# would otherwise loop over, or to set the filter's own variables.
hearth_nb_cutover_skip_key() {
  local key="$1"
  case "${key}" in
    PATH|PYTHONPATH|PYTHONHOME|PYTHONEXECUTABLE|HOME|\
    LD_LIBRARY_PATH|LD_PRELOAD|\
    HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|http_proxy|https_proxy|all_proxy|\
    SSL_CERT_FILE|SSL_CERT_DIR|REQUESTS_CA_BUNDLE|\
    BASH_ENV|PYTHONSTARTUP|\
    HEARTH_NB_CUTOVER|HEARTH_NB_TEST_DAEMON|HEARTH_NB_MAIL_FIXTURE|HEARTH_NB_RESEARCH_FIXTURE|HEARTH_NB_PRODUCTION_TOKEN|\
    HEARTH_LAUNCH_AGENT_LABEL|HEARTH_ALLOWED_TEST_BOT_IDS|\
    DYLD_*|LD_*|_hearth_*|hearth_nb_*)
      return 0
      ;;
    *[!A-Za-z0-9_]*|[0-9]*)
      return 0
      ;;
  esac
  return 1
}

# True when the name is a shell identifier. Not an allow-list of imports.
hearth_nb_dotenv_key_ok() {
  local key="$1"
  case "${key}" in
    [A-Za-z_][A-Za-z0-9_]*) ;;
    *) return 1 ;;
  esac
  case "${key}" in
    *[!A-Za-z0-9_]*) return 1 ;;
  esac
  return 0
}

# True when the value is literal text. `$()`, backticks, and other shell
# syntax are rejected so the line cannot be executed.
hearth_nb_dotenv_value_ok() {
  local value="$1"
  # shellcheck disable=SC2016
  if printf '%s' "${value}" | /usr/bin/grep -q '[$`\\;&|<>()]'; then
    return 1
  fi
  return 0
}

# mode is "check" (reject the file on any non-literal line) or "apply".
hearth_nb_dotenv_scan() {
  local env_file="$1"
  local mode="$2"
  local line key value
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "${line}" ]] && continue
    case "${line}" in
      "#"*) continue ;;
    esac
    if [[ "${line}" == export[[:space:]]* ]]; then
      line="${line#export}"
      line="${line#"${line%%[![:space:]]*}"}"
    fi
    case "${line}" in
      *=*) ;;
      *)
        [[ "${mode}" == "check" ]] && return 1
        continue
        ;;
    esac
    key="${line%%=*}"
    value="${line#*=}"
    if ! hearth_nb_dotenv_key_ok "${key}" || ! hearth_nb_dotenv_value_ok "${value}"; then
      [[ "${mode}" == "check" ]] && return 1
      continue
    fi
    if [[ "${mode}" == "apply" ]]; then
      if hearth_nb_cutover_skip_key "${key}"; then
        continue
      fi
      # The value is already checked to be literal, and this expansion does
      # not scan the value for substitutions.
      export "${key}=${value}"
    fi
  done < "${env_file}"
  return 0
}

hearth_nb_source_dotenv_for_cutover() {
  local env_file="${1:-}"
  unset HEARTH_NB_CUTOVER
  unset HEARTH_NB_TEST_DAEMON
  unset HEARTH_NB_MAIL_FIXTURE
  unset HEARTH_NB_RESEARCH_FIXTURE
  if [[ -z "${env_file}" || ! -f "${env_file}" ]]; then
    return 0
  fi
  # Validate every line before exporting any of them. A command in the file
  # must not run, and must not sit next to a partial import.
  if ! hearth_nb_dotenv_scan "${env_file}" check; then
    echo "error: refusing Application Support .env because a line is not a literal KEY=value." >&2
    return 1
  fi
  hearth_nb_dotenv_scan "${env_file}" apply
  unset HEARTH_NB_CUTOVER
  unset HEARTH_NB_TEST_DAEMON
  unset HEARTH_NB_MAIL_FIXTURE
  unset HEARTH_NB_RESEARCH_FIXTURE
}

# Allow-list only: non-secret keys needed by hearth_nb doctor / settings probes.
hearth_nb_dotenv_key_allowed_for_doctor() {
  local key="$1"
  case "${key}" in
    *_TOKEN|*_KEY|*_SECRET)
      return 1
      ;;
  esac
  case "${key}" in
    HEARTH_DATA_DIR|\
    HEARTH_OLLAMA_BASE_URL|HEARTH_OLLAMA_MODEL|HEARTH_OLLAMA_NUM_CTX|\
    HEARTH_INSTALL_RAM_GB|HEARTH_OLLAMA_KEEP_ALIVE|HEARTH_OLLAMA_PRELOAD_ON_STARTUP|\
    HEARTH_OLLAMA_REASONING_EFFORT|HEARTH_INTENT_ROUTER|\
    HEARTH_TRACING|HEARTH_TRACING_MAX_TURNS|HEARTH_TRACING_MAX_MB|\
    HEARTH_DOCUMENT_MAX_BYTES|HEARTH_DOCUMENT_MAX_PAGES|\
    HEARTH_DOCUMENT_MAX_STORED_CHARS|HEARTH_DOCUMENT_EXTRACT_TIMEOUT_SEC|\
    HEARTH_NB_DOCUMENT_QA_ENABLED|HEARTH_NB_DOC_FOLLOWUP_ENABLED|\
    HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED|\
    HEARTH_TELEGRAM_ALLOWED_CHAT_IDS|HEARTH_TELEGRAM_ALLOW_UNRESTRICTED)
      return 0
      ;;
  esac
  return 1
}

hearth_nb_dotenv_scan_doctor_allowlist() {
  local env_file="$1"
  local line key value
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "${line}" ]] && continue
    case "${line}" in
      "#"*) continue ;;
    esac
    if [[ "${line}" == export[[:space:]]* ]]; then
      line="${line#export}"
      line="${line#"${line%%[![:space:]]*}"}"
    fi
    case "${line}" in
      *=*) ;;
      *) return 1 ;;
    esac
    key="${line%%=*}"
    value="${line#*=}"
    if ! hearth_nb_dotenv_key_ok "${key}" || ! hearth_nb_dotenv_value_ok "${value}"; then
      return 1
    fi
    if hearth_nb_dotenv_key_allowed_for_doctor "${key}"; then
      export "${key}=${value}"
    fi
  done < "${env_file}"
  return 0
}

hearth_nb_source_dotenv_for_doctor() {
  local env_file="${1:-}"
  if [[ -z "${env_file}" || ! -f "${env_file}" ]]; then
    return 0
  fi
  if ! hearth_nb_dotenv_scan_doctor_allowlist "${env_file}"; then
    echo "error: refusing Application Support .env because a line is not a literal KEY=value." >&2
    return 1
  fi
  return 0
}

# Match DaemonManager.environmentForNbStatus: non-secret .env keys, nb launch label.
hearth_nb_environment_for_nb_status() {
  local app_support="$1"
  local env_file="${app_support}/.env"
  unset HEARTH_NB_CUTOVER HEARTH_NB_TEST_DAEMON HEARTH_NB_MAIL_FIXTURE HEARTH_NB_RESEARCH_FIXTURE HEARTH_NB_PRODUCTION_TOKEN
  unset HEARTH_LAUNCH_AGENT_LABEL HEARTH_ALLOWED_TEST_BOT_IDS
  unset PYTHONPATH PYTHONHOME PYTHONEXECUTABLE
  unset LD_LIBRARY_PATH LD_PRELOAD
  unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
  unset SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE BASH_ENV PYTHONSTARTUP
  export PATH="/usr/bin:/bin:/usr/sbin:/sbin"
  export HEARTH_LAUNCH_AGENT_LABEL="com.hearth.nb"
  export HEARTH_DATA_DIR="${app_support}/data"
  if [[ -f "${env_file}" ]]; then
    hearth_nb_source_dotenv_for_doctor "${env_file}" || return 1
  fi
  unset HEARTH_NB_CUTOVER HEARTH_NB_TEST_DAEMON HEARTH_NB_MAIL_FIXTURE HEARTH_NB_RESEARCH_FIXTURE HEARTH_NB_PRODUCTION_TOKEN
  export PATH="/usr/bin:/bin:/usr/sbin:/sbin"
  export HEARTH_LAUNCH_AGENT_LABEL="com.hearth.nb"
  export HEARTH_DATA_DIR="${app_support}/data"
  return 0
}
