#!/usr/bin/env bash
# HEA-207: Mac verification — N consecutive real search_web_sync calls (network).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
N="${1:-20}"
QUERY="${2:-hearth web search smoke}"

cd "$ROOT"
if [[ -d .venv ]]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
fi

export PYTHONPATH="${ROOT}/hearth-nb/src:${PYTHONPATH:-}"

python3 - "$N" "$QUERY" <<'PY'
import sys

from hearth_nb.web_search_runtime import SEARCH_ALL_BACKENDS_FAILED_MESSAGE, search_web_sync

n = int(sys.argv[1])
query = sys.argv[2]
ok = 0
for i in range(n):
    body = search_web_sync(query)
    if body.startswith("Search results:\n") and body.strip() != "Search results:":
        ok += 1
    print(f"{i + 1}/{n}\t{'ok' if body.startswith('Search results:') else 'fail'}\t{body[:80]}")
print(f"non_empty={ok}/{n}")
if ok < n:
    print(f"(failure message when all backends fail: {SEARCH_ALL_BACKENDS_FAILED_MESSAGE!r})")
sys.exit(0 if ok >= max(1, n - 1) else 1)
PY
