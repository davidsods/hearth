#!/usr/bin/env python3
"""Generate docs/repo-map.md from first-line module docstrings under src/."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
OUT = REPO / "docs" / "repo-map.md"


def first_line_docstring(path: Path) -> str:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return "(parse error)"
    doc = ast.get_docstring(tree)
    if not doc:
        return "(no module docstring)"
    return doc.strip().splitlines()[0].strip()


def tree_lines(dir_path: Path, prefix: str = "") -> list[str]:
    lines: list[str] = []
    entries = sorted(dir_path.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            lines.append(f"{prefix}{entry.name}/")
            lines.extend(tree_lines(entry, prefix + "  "))
            continue
        if entry.suffix != ".py":
            continue
        if entry.name == "__init__.py":
            label = f"{entry.parent.relative_to(SRC).as_posix()}/"
            desc = first_line_docstring(entry)
            lines.append(f"{prefix}`{label}` — {desc}")
        else:
            rel = entry.relative_to(SRC).as_posix()
            desc = first_line_docstring(entry)
            lines.append(f"{prefix}`{rel}` — {desc}")
    return lines


def main() -> int:
    if not SRC.is_dir():
        print(f"missing {SRC}", file=sys.stderr)
        return 1
    body = tree_lines(SRC)
    text = "\n".join(
        [
            "# Repo map (generated)",
            "",
            "Short tree of `src/` Python modules with one-line descriptions from module docstrings.",
            "",
            "Regenerate after adding or renaming packages:",
            "",
            "```bash",
            "./scripts/repo-map.sh",
            "```",
            "",
            "Do not hand-edit this file; update module docstrings and re-run the script.",
            "",
            "```text",
            "src/",
            *body,
            "```",
            "",
        ]
    )
    OUT.write_text(text, encoding="utf-8")
    print(f"Wrote {OUT.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())