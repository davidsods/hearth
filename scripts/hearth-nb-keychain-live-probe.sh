#!/usr/bin/env bash
# HEA-260 opt-in Mac login-keychain probe (synthetic values only).
# Not run in CI. Requires macOS and HEARTH_KEYCHAIN_LIVE=1.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "hearth-nb-keychain-live-probe: macOS only" >&2
  exit 1
fi

if [[ "${HEARTH_KEYCHAIN_LIVE:-}" != "1" ]]; then
  echo "Set HEARTH_KEYCHAIN_LIVE=1 to run this probe (synthetic values only; not for CI)." >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="${REPO_ROOT}:${REPO_ROOT}/hearth-nb/src"

NB_PY="${HEARTH_NB_PYTHON:-}"
if [[ -z "${NB_PY}" ]]; then
  if [[ -n "${VIRTUAL_ENV:-}" && -x "${VIRTUAL_ENV}/bin/python" ]]; then
    NB_PY="${VIRTUAL_ENV}/bin/python"
  else
    NB_PY="$(command -v python3)"
  fi
fi
NB_PY="$(command -v "${NB_PY}")"
[[ "${NB_PY}" = /* ]] || NB_PY="${PWD}/${NB_PY}"

cleanup() {
  local status=$? child
  trap - EXIT
  trap '' INT TERM
  # $! may be unset if the probe failed before starting pytest (including on Bash 3.2).
  set +u
  child=$!
  if [[ -n "${child}" ]]; then
    # Wait for the writer to stop before removing its item, even on Ctrl-C.
    kill -TERM "${child}" 2>/dev/null || true
    wait "${child}" 2>/dev/null || true
    if ! "${NB_PY}" -B -c '
import os
from hearth_nb.keychain import GOOGLE_OAUTH_SERVICE, delete_secret

delete_secret(GOOGLE_OAUTH_SERVICE, os.environ["HEARTH_KEYCHAIN_PROBE_ACCOUNT"])
' 2>/dev/null; then
      echo "hearth-nb-keychain-live-probe: synthetic Keychain cleanup failed" >&2
      [[ "${status}" -ne 0 ]] || status=1
    fi
  fi
  if [[ -n "${PROBE_TMP}" ]]; then
    rm -rf -- "${PROBE_TMP}" || status=1
  fi
  exit "${status}"
}

PROBE_TEMPLATE="$("${NB_PY}" -I -B -S -c '
import os
import plistlib
import shutil
import stat
import subprocess
from pathlib import Path
from xml.etree import ElementTree


def saved_data_directory():
    plist = Path.home() / "Library/LaunchAgents/com.hearth.nb.plist"
    try:
        fd = os.open(plist, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as config:
        if not stat.S_ISREG(os.fstat(config.fileno()).st_mode):
            raise ValueError("expected a regular plist file")
        contents = config.read()
    plutil = shutil.which("plutil")
    if plutil:
        # Lint the same bytes that will be parsed without reopening the path.
        subprocess.run([plutil, "-lint", "--", "-"], input=contents, capture_output=True, check=True)
    elif not contents.startswith(b"bplist00"):
        root = ElementTree.fromstring(contents)
        if root.tag != "plist" or len(root) != 1:
            raise ValueError("expected exactly one top-level plist object")
    environment = plistlib.loads(contents).get("EnvironmentVariables", {})
    if not isinstance(environment, dict):
        raise ValueError("expected an EnvironmentVariables dictionary")
    if "HEARTH_DATA_DIR" not in environment:
        return None
    value = environment["HEARTH_DATA_DIR"]
    if not isinstance(value, str) or "\0" in value or not Path(value).is_absolute():
        raise ValueError("expected an absolute data directory")
    return Path(value)


parent = Path(os.environ.get("TMPDIR") or "/tmp").resolve(strict=True)
default_support = Path.home() / "Library/Application Support/Hearth"
# Match the LaunchAgent launcher, including its fallback for an empty override.
app_support = os.environ.get("HEARTH_APP_SUPPORT") or default_support
protected = [default_support / "data", Path(app_support) / "data"]
if "HEARTH_DATA_DIR" in os.environ:
    protected.append(Path(os.environ["HEARTH_DATA_DIR"]).expanduser())
try:
    saved_data = saved_data_directory()
except Exception:
    raise SystemExit("hearth-nb-keychain-live-probe: cannot safely read the LaunchAgent data directory") from None
if saved_data is not None:
    protected.append(saved_data)

# Compare directory identities to catch aliases on case-insensitive volumes.
ancestors = (parent, *parent.parents)
ancestor_names = {str(path).casefold() for path in ancestors}
ancestor_stats = [path.stat() for path in ancestors]
refusal = "hearth-nb-keychain-live-probe: TMPDIR is inside a production Hearth data directory"
for directory in protected:
    if str(directory.resolve()).casefold() in ancestor_names:
        raise SystemExit(refusal)
    try:
        identity = directory.stat()
    except FileNotFoundError:
        continue
    if any(os.path.samestat(identity, ancestor) for ancestor in ancestor_stats):
        raise SystemExit(refusal)

print(parent / "hearth-keychain-probe.XXXXXX")
')"
PROBE_TMP=""
setup_signal=0
trap cleanup EXIT
# Defer exit until the shell owns the new path, even if the signal hits the process group.
trap 'setup_signal=130' INT
trap 'setup_signal=143' TERM
PROBE_TMP="$(
  trap '' INT TERM
  exec mktemp -d "${PROBE_TEMPLATE}"
)"
trap 'exit 130' INT
trap 'exit 143' TERM
if (( setup_signal != 0 )); then
  exit "${setup_signal}"
fi

export HEARTH_DATA_DIR="${PROBE_TMP}/data"
unset HEARTH_HEARTH_DB HEARTH_NB_KEYCHAIN_DATA_PROTECTION
HEARTH_KEYCHAIN_PROBE_ACCOUNT="$("${NB_PY}" -c 'import uuid; print(f"synthetic-hea260-{uuid.uuid4()}")')"
export HEARTH_KEYCHAIN_PROBE_ACCOUNT
mkdir -p "${HEARTH_DATA_DIR}"
cd "${PROBE_TMP}"

echo "Using interpreter: ${NB_PY}"
echo "Running opt-in pytest live keychain module (no secret values printed)..."
"${NB_PY}" -B -m pytest -p no:cacheprovider \
  "${REPO_ROOT}/hearth-nb/tests/test_hearth_nb_keychain_live.py::TestLiveKeychain" -q "$@" &
wait "$!"
