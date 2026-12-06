"""AST guard: hearth-nb runtime must not import hearth_daemon (HEA-163)."""

from __future__ import annotations

import ast
from pathlib import Path

_PKG_ROOT = Path(__file__).resolve().parents[1] / "src" / "hearth_nb"


def _iter_py_files() -> list[Path]:
    return sorted(p for p in _PKG_ROOT.rglob("*.py") if p.is_file())


def _module_name(path: Path) -> str:
    rel = path.relative_to(_PKG_ROOT.parent).with_suffix("")
    return ".".join(rel.parts)


def _collect_imports(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_runtime_modules_do_not_import_hearth_daemon() -> None:
    violations: list[str] = []
    for path in _iter_py_files():
        mod = _module_name(path)
        # eval capture + test_quality graders may import frozen hearth_daemon check helpers.
        if mod.startswith("hearth_nb.eval") or mod.startswith("hearth_nb.test_quality"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for imported in sorted(_collect_imports(tree)):
            if imported == "hearth_daemon" or imported.startswith("hearth_daemon."):
                violations.append(f"{mod} imports {imported}")
    assert not violations, "hearth_daemon imports in runtime:\n" + "\n".join(violations)