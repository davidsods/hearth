#!/usr/bin/env python3
"""Report (or enforce) direct os.environ / os.getenv reads under hearth-nb/src.

Allowed paths are listed in hearth-nb/environ-read-allowlist.txt (repo-relative).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
NB_SRC = REPO_ROOT / "hearth-nb" / "src"
ALLOWLIST = REPO_ROOT / "hearth-nb" / "environ-read-allowlist.txt"
READ_RE = re.compile(r"\bos\.(?:environ|getenv)\b")


def load_allowlist() -> set[str]:
    if not ALLOWLIST.is_file():
        return set()
    lines = []
    for line in ALLOWLIST.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            lines.append(line)
    return set(lines)


def iter_py_files() -> list[Path]:
    return sorted(NB_SRC.rglob("*.py"))


def rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--enforce",
        action="store_true",
        help="Exit 1 when reads exist outside the allowlist (default: report only).",
    )
    args = parser.parse_args()
    allowed = load_allowlist()
    violations: list[tuple[str, int, str]] = []
    total_reads = 0
    allowed_reads = 0
    for path in iter_py_files():
        r = rel(path)
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if READ_RE.search(line):
                total_reads += 1
                if r in allowed:
                    allowed_reads += 1
                else:
                    violations.append((r, lineno, line.strip()))
    outside = total_reads - allowed_reads
    mode = "enforce" if args.enforce else "report"
    print(
        f"hearth-nb environ reads ({mode}): total={total_reads} "
        f"allowlisted={allowed_reads} outside_allowlist={outside}"
    )
    for r, lineno, content in violations[:40]:
        print(f"  {r}:{lineno}: {content}")
    if len(violations) > 40:
        print(f"  ... and {len(violations) - 40} more")
    if args.enforce and violations:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())