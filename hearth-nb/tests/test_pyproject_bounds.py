"""Packaging metadata guards (install caps aligned with the hash lock)."""

from __future__ import annotations

import tomllib
from pathlib import Path


def test_requires_python_excludes_3_15():
    """readability-lxml==0.9 in requirements.hashes.lock needs Python <3.15."""
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    meta = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    requires = meta["requires-python"]
    assert "<3.15" in requires, requires