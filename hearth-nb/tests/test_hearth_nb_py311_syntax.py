"""hearth-nb sources must parse under Python 3.11 grammar (repo requires >=3.11)."""

from __future__ import annotations

import ast
from pathlib import Path

_HEARTH_NB_SRC = Path(__file__).resolve().parents[1] / "src" / "hearth_nb"


def test_hearth_nb_sources_parse_as_python_311() -> None:
    failures: list[str] = []
    for path in sorted(_HEARTH_NB_SRC.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        try:
            ast.parse(source, filename=str(path), feature_version=(3, 11))
        except SyntaxError as exc:
            failures.append(f"{path.relative_to(_HEARTH_NB_SRC.parent)}:{exc.lineno}: {exc.msg}")
    assert not failures, "3.11 syntax errors:\n" + "\n".join(failures)