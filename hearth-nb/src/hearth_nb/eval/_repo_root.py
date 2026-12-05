"""Resolve monorepo root (parent of ``evals/``) from hearth-nb package layout."""

from __future__ import annotations

from pathlib import Path


def find_repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "evals" / "v2.yaml").is_file():
            return parent
    # hearth-nb/src/hearth_nb/eval -> repo root
    return here.parents[4]