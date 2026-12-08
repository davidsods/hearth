#!/usr/bin/env python3
"""Cutover guardrails for PRs (PR0 of the hearth-nb cutover).

1. Freeze: a PR that changes anything under src/hearth_daemon/ fails unless it has
   the `cutover` label. Under the label, deletions and moves out of hearth_daemon
   are expected; other edits are allowed but reported.
2. Size rule (AGENTS.md "Ticket and PR rules" rule 2, ~400 changed lines): a PR with
   the `cutover` label is exempt only when most (>50%) of its changed lines are
   renames or deletions (git rename detection, -M). Reported here; the size rule
   itself stays a review/queue rule, as before.

Both exceptions expire when src/hearth_daemon is deleted.

Inputs (env): GITHUB_BASE_SHA, GITHUB_HEAD_SHA, PR_LABELS (comma list).
Usage: scripts/ci-cutover-guard.py [--base SHA] [--head SHA] [--labels a,b]
Exit 0 = ok, 1 = freeze violation.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

FROZEN = "src/hearth_daemon/"
LABEL = "cutover"
SIZE_LIMIT = 400


@dataclass
class DiffSummary:
    frozen_changed: list[str] = field(default_factory=list)  # status path (for the freeze)
    rename_lines: int = 0  # lines in pure renames / moves (counted as the old file's size)
    delete_lines: int = 0
    other_lines: int = 0  # added+removed lines outside renames and deletions

    @property
    def total(self) -> int:
        return self.rename_lines + self.delete_lines + self.other_lines

    @property
    def mostly_moves(self) -> bool:
        return self.total > 0 and (self.rename_lines + self.delete_lines) * 2 > self.total


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


def summarize(repo: Path, base: str, head: str) -> DiffSummary:
    s = DiffSummary()
    rng = f"{base}...{head}"
    status = _git(repo, "diff", "--name-status", "-M", rng).splitlines()
    numstat = {}
    for line in _git(repo, "diff", "--numstat", "-M", "--no-renames", rng).splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            a, d, p = parts
            numstat[p] = (int(a) if a.isdigit() else 0, int(d) if d.isdigit() else 0)
    for line in status:
        parts = line.split("\t")
        code = parts[0]
        paths = parts[1:]
        if any(p.startswith(FROZEN) for p in paths):
            s.frozen_changed.append(f"{code} {' -> '.join(paths)}")
        if code.startswith("R"):
            old, new = paths[0], paths[1]
            _, removed = numstat.get(old, (0, 0))
            added, _ = numstat.get(new, (0, 0))
            sim = int(code[1:] or "100")
            moved = max(removed, added)
            changed = round(moved * (100 - sim) / 100)
            s.rename_lines += moved - changed
            s.other_lines += changed
        elif code == "D":
            s.delete_lines += sum(numstat.get(paths[0], (0, 0)))
        else:
            s.other_lines += sum(numstat.get(paths[-1], (0, 0)))
    return s


def evaluate(s: DiffSummary, labels: set[str]) -> tuple[int, list[str]]:
    msgs: list[str] = []
    has = LABEL in labels
    rc = 0
    if s.frozen_changed:
        if has:
            msgs.append(f"FREEZE: ok - {len(s.frozen_changed)} hearth_daemon path(s) changed under the '{LABEL}' label")
            edits = [c for c in s.frozen_changed if not c.startswith(("D ", "R"))]
            if edits:
                msgs.append("FREEZE: note - non-move edits inside hearth_daemon (allowed under the label, keep them minimal):")
                msgs += [f"  {c}" for c in edits[:20]]
        else:
            rc = 1
            msgs.append(f"FREEZE: FAIL - src/hearth_daemon is frozen (hearth-nb cutover). Changed:")
            msgs += [f"  {c}" for c in s.frozen_changed[:40]]
            msgs.append(f"Only cutover PRs may touch it: add the '{LABEL}' label (moves/deletions out of hearth_daemon). See AGENTS.md.")
    else:
        msgs.append("FREEZE: ok - no hearth_daemon changes")
    size = (f"SIZE: {s.total} changed lines (renames {s.rename_lines}, deletions {s.delete_lines}, other {s.other_lines}); "
            f"rule ~{SIZE_LIMIT}")
    if s.total <= SIZE_LIMIT:
        msgs.append(size + " - within the rule")
    elif has and s.mostly_moves:
        msgs.append(size + f" - EXEMPT ('{LABEL}' label and mostly renames/deletions)")
    elif has:
        msgs.append(size + f" - OVER: the '{LABEL}' exemption needs >50% renames/deletions; split the PR")
    else:
        msgs.append(size + " - OVER the size rule; split the PR (AGENTS.md rule 2)")
    return rc, msgs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default=os.environ.get("GITHUB_BASE_SHA", "origin/main"))
    ap.add_argument("--head", default=os.environ.get("GITHUB_HEAD_SHA", "HEAD"))
    ap.add_argument("--labels", default=os.environ.get("PR_LABELS", ""))
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]))
    a = ap.parse_args(argv)
    labels = {x.strip() for x in a.labels.split(",") if x.strip()}
    s = summarize(Path(a.repo), a.base, a.head)
    rc, msgs = evaluate(s, labels)
    for m in msgs:
        print(m)
    return rc


if __name__ == "__main__":
    sys.exit(main())
