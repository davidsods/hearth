#!/usr/bin/env bash
# Python selection for venv-nb. Sourced, not executed.
# Dev/repo installs pin .python-for-venv to python3.13.
# The bundled app bootstrap does not call the repo resolver.

hearth_nb_python_supported() {
  local py="$1"
  [[ -n "${py}" && -x "${py}" ]] || return 1
  "${py}" -c 'import sys; v=sys.version_info[:2]; raise SystemExit(0 if (3, 11) <= v < (3, 15) else 1)'
}

hearth_nb_require_python() {
  local py="$1"
  local ver=""
  if [[ -x "${py}" ]]; then
    ver="$("${py}" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null)" || true
  fi
  if [[ -z "${ver}" ]]; then
    ver="unknown"
  fi
  if ! hearth_nb_python_supported "${py}"; then
    echo "error: venv-nb Python ${ver} (${py}) is outside >=3.11,<3.15" >&2
    exit 1
  fi
}

# Prints the interpreter path. Writes .python-for-venv when it was missing.
hearth_nb_resolve_repo_python() {
  local app_support="$1"
  local hint="${app_support}/.python-for-venv"
  local py=""
  mkdir -p "${app_support}"
  if [[ -f "${hint}" ]]; then
    py="$(tr -d '[:space:]' < "${hint}")"
  elif command -v python3.13 >/dev/null 2>&1; then
    py="$(command -v python3.13)"
    printf '%s\n' "${py}" > "${hint}"
  else
    echo "error: pin .python-for-venv to python3.13 (python3.13 was not found)" >&2
    exit 1
  fi
  if [[ ! -x "${py}" ]]; then
    echo "error: .python-for-venv is not executable: ${py}" >&2
    exit 1
  fi
  hearth_nb_require_python "${py}"
  printf '%s\n' "${py}"
}
