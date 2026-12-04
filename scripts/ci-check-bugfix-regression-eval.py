#!/usr/bin/env python3
"""Warn when agent-behavior files change without eval dataset updates (HEA-69)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BEHAVIOR_PREFIXES = (
    "src/hearth_daemon/agent.py",
    "src/hearth_daemon/session.py",
    "src/hearth_daemon/turn_policy.py",
    "src/hearth_daemon/tools/",
    "src/hearth_daemon/skills/",
    "src/hearth_daemon/reply_sanitize.py",
    "src/hearth_daemon/preference_reply.py",
)


def _git_diff_names(base: str) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "HEAD~1"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
        )
    return [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]


def main() -> int:
    if os.environ.get("BUGFIX_EVAL_EXEMPT", "").strip() in ("1", "true", "yes"):
        print("BUGFIX_EVAL: exempt (BUGFIX_EVAL_EXEMPT)")
        return 0

    base = os.environ.get("GITHUB_BASE_SHA") or os.environ.get("CI_MERGE_BASE", "origin/main")
    names = _git_diff_names(base)
    if not names:
        print("BUGFIX_EVAL: no diff names (skip)")
        return 0

    behavior_hits = [
        n
        for n in names
        if n.startswith(BEHAVIOR_PREFIXES) or any(n.startswith(p) for p in BEHAVIOR_PREFIXES)
    ]
    eval_hits = [n for n in names if n.startswith("evals/") and n.endswith((".yaml", ".yml"))]
    if not behavior_hits:
        print("BUGFIX_EVAL: ok (no behavior paths in diff)")
        return 0
    if eval_hits:
        print("BUGFIX_EVAL: ok (evals updated:", ", ".join(eval_hits[:5]), "...)")
        return 0

    print(
        "BUGFIX_EVAL_HINT: behavior paths changed without evals/*.yaml updates.",
        file=sys.stderr,
    )
    print(
        "Add a named regression case (docs/REGRESSION-EVAL-POLICY.md) or set BUGFIX_EVAL_EXEMPT=1.",
        file=sys.stderr,
    )
    for path in behavior_hits[:12]:
        print(f"  behavior: {path}", file=sys.stderr)
    # Advisory only — do not fail CI until policy is widely adopted.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())