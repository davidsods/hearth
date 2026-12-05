#!/usr/bin/env bash
# Prove pip --require-hashes rejects a tampered wheel hash (HEA-150).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LOCK="$ROOT/hearth-nb/requirements.hashes.lock"
TMP="$(mktemp)"
VENV="$(mktemp -d)"
trap 'rm -f "$TMP"; rm -rf "$VENV"' EXIT

python3 - <<'PY' "$LOCK" "$TMP"
import re
import sys
from pathlib import Path

src = Path(sys.argv[1]).read_text()
m = re.search(r"^(nanobot-ai==\S+ \\.*)(?=^[a-zA-Z0-9])", src, re.MULTILINE | re.DOTALL)
if not m:
    raise SystemExit("nanobot-ai pin not found in lock file")
block = m.group(1)
lines = block.splitlines()
out: list[str] = [lines[0]]
for line in lines[1:]:
    if line.lstrip().startswith("--hash="):
        continue
    out.append(line)
bad = "    --hash=sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
tampered = "\n".join([*out[:1], bad, *out[1:]])
Path(sys.argv[2]).write_text(src.replace(block, tampered, 1))
PY

python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install -U pip >/dev/null
set +e
"$VENV/bin/python" -m pip install --no-cache-dir --require-hashes -r "$TMP" >/dev/null 2>&1
status=$?
set -e
if [[ "$status" -eq 0 ]]; then
  echo "tampered nanobot-ai hash unexpectedly installed" >&2
  exit 1
fi

echo "hash pin correctly rejected tampered nanobot-ai wheel hash"