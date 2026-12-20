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

hearth_nb_require_venv_root() {
  local venv="$1"
  if [[ -L "${venv}" ]]; then
    echo "error: refusing symlinked venv-nb at ${venv}" >&2
    return 1
  fi
}

# HEA-348 removed this module without bumping the wheel version. Pip can reuse
# the old install or leave files it does not track.
hearth_nb_remove_stale_action_fixture() {
  local venv="$1"
  "${venv}/bin/python" -IB - "${venv}" <<'PY'
from pathlib import Path
import sys
import sysconfig

venv = Path(sys.argv[1])
if venv.is_symlink():
    raise SystemExit("error: refusing symlinked venv-nb")
venv = venv.resolve()
prefix = Path(sys.prefix)
site_packages = Path(sysconfig.get_path("purelib"))
if prefix.resolve() != venv or not site_packages.is_relative_to(prefix):
    raise SystemExit("error: refusing stale module cleanup outside venv-nb")

browser = venv / site_packages.relative_to(prefix) / "hearth_nb" / "browser"
if browser.resolve() == browser:
    (browser / "action_fixture.py").unlink(missing_ok=True)
    (browser / "action_fixture.pyc").unlink(missing_ok=True)
    cache = browser / "__pycache__"
    if not cache.is_symlink():
        for bytecode in cache.glob("action_fixture.*.pyc"):
            bytecode.unlink(missing_ok=True)
PY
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
