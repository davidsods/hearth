#!/usr/bin/env bash
# HEA-151: check a reviewed pin; never upgrade a host install.
set -euo pipefail
usage='Usage: bash scripts/nanobot-upgrade-check.sh VERSION [REVIEWED_BASELINE_LOCK]'
[[ "${1:-}" != "--help" ]] || { echo "$usage"; exit 0; }
if [[ $# -lt 1 || $# -gt 2 || ! "${1:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "$usage" >&2
  exit 2
fi
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Resolve a user-supplied relative path before changing directory.
lock="$root/hearth-nb/requirements.hashes.lock"
baseline="${2:-$lock}"
if [[ $# -eq 1 ]]; then echo "Pinned-version smoke only (no separate baseline lock)."; fi
[[ "$baseline" = /* ]] || baseline="$PWD/$baseline"
if [[ ! -f "$baseline" ]]; then
  echo "Baseline lock not found: $baseline" >&2
  exit 2
fi
cd "$root"
python="${PYTHON:-python3}"
candidate="$1"
"$python" -I - "$candidate" "$lock" "$baseline" <<'PY'
import re
import socket
import sys
import tomllib
from pathlib import Path

expected, lock, baseline = sys.argv[1:]
def pin(path):
    versions = re.findall(r"^nanobot-ai==(\d+\.\d+\.\d+)(?:\s|$)", Path(path).read_text(), re.M)
    if len(versions) != 1:
        raise SystemExit(f"Expected exactly one nanobot-ai pin in {path}.")
    return versions[0]

deps = tomllib.loads(Path("hearth-nb/pyproject.toml").read_text())["project"]["dependencies"]
if f"nanobot-ai=={expected}" not in deps or pin(lock) != expected:
    raise SystemExit("Candidate must match the reviewed branch pin and full hash lock; stay pinned.")
print(f"Baseline {pin(baseline)}; candidate {expected}")
with socket.socket() as listener:
    try:
        listener.bind(("127.0.0.1", 11434))
    except OSError as exc:
        raise SystemExit("Loopback port 11434 is unavailable; use an isolated runner without stopping the host service.") from exc

PY

tmp="$(mktemp -d "${TMPDIR:-/tmp}/hearth-nanobot-upgrade.XXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p "$tmp/home" "$tmp/scratch" "$tmp/tiktoken-cache"
# Do not inherit Telegram tokens, live provider URLs or user configuration.
clean() {
  env -i PATH="$PATH" HOME="$tmp/home" TMPDIR="$tmp/scratch" \
    PIP_REQUIRE_VIRTUALENV=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 "$@"
}
install_nb() {
  local venv="$1" requirements="$2"
  clean "$python" -m venv "$venv"
  clean "$venv/bin/python" -m pip install -q --require-hashes -r "$requirements"
  clean "$venv/bin/python" -m pip install -q pip-licenses
}
nb="$tmp/nb"
daemon="$tmp/daemon"
install_nb "$nb" "$lock"
clean "$nb/bin/python" -I - "$candidate" <<'PY'
from importlib.metadata import version
import sys
actual = version("nanobot-ai")
if actual != sys.argv[1]:
    raise SystemExit(f"Installed nanobot-ai {actual} does not match the requested candidate.")
print(f"Installed reviewed nanobot-ai {actual}")
PY

clean "$nb/bin/python" -m piplicenses --format=json > "$tmp/candidate.json"
if cmp -s "$baseline" "$lock"; then
  cp "$tmp/candidate.json" "$tmp/baseline.json"
else
  install_nb "$tmp/baseline" "$baseline"
  clean "$tmp/baseline/bin/python" -m piplicenses --format=json > "$tmp/baseline.json"
fi
"$python" -I - "$tmp/baseline.json" "$tmp/candidate.json" <<'PY'
import json
import sys
from pathlib import Path

def licenses(path):
    return {row["Name"].lower(): row["License"] for row in json.loads(Path(path).read_text())}

before, after = map(licenses, sys.argv[1:])
print("License changes (package: baseline -> candidate):")
for name in sorted(before.keys() | after.keys()):
    if before.get(name) != after.get(name):
        print(f"  {name}: {before.get(name, '(absent)')} -> {after.get(name, '(absent)')}")
if before == after:
    print("  none")
PY

clean HEARTH_LICENSE_PROJECT_ROOT="$root/hearth-nb" HEARTH_LICENSE_LABEL=hearth-nb \
  HEARTH_LICENSE_CHECK_PYTHON="$nb/bin/python" HEARTH_LICENSE_CHECK_SKIP_INSTALL=1 \
  bash scripts/license-check.sh
clean "$nb/bin/python" -m pip install -q --no-deps -e hearth-nb
clean "$nb/bin/python" -m pip check
# The daemon and nb pin incompatible dependencies. Mirror CI's separate venvs.
clean "$python" -m venv "$daemon"
clean "$daemon/bin/python" -m pip install -q -e '.[dev]'
clean HEARTH_LICENSE_CHECK_PYTHON="$daemon/bin/python" HEARTH_LICENSE_CHECK_SKIP_INSTALL=1 \
  bash scripts/license-check.sh
nb_site="$(clean "$nb/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
clean TIKTOKEN_CACHE_DIR="$tmp/tiktoken-cache" \
  "$daemon/bin/python" -c 'import tiktoken; tiktoken.get_encoding("cl100k_base")'
# The existing egress gate binds :11434. Never stop the host's Ollama for it.
clean TIKTOKEN_CACHE_DIR="$tmp/tiktoken-cache" \
  PYTHONPATH="$root/hearth-nb/src:$root/hearth-nb-dev/src:$root/src:$nb_site" \
  "$daemon/bin/python" scripts/ci_egress_privacy_gate.py
echo "Hermetic preflight passed for nanobot-ai $candidate. No upgrade was applied."
