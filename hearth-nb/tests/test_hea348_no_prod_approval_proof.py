"""HEA-348: hearth_nb prod package has no telegram_approval_proof / proof-forging helper."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import pkgutil
from pathlib import Path

import pytest

import hearth_nb

_SRC = Path(hearth_nb.__file__).resolve().parent
_FORBIDDEN_NAMES = {"telegram_approval_proof"}
# Production code that legitimately binds each real approval context var.
_PROOF_SETTERS = {
    "_APPROVAL_USER_ID": {"hearth_nb.approvals"},
    "_TELEGRAM_REPLY_IDS": {"hearth_nb.channels.telegram"},
    "_TELEGRAM_CALLBACK_PROOF": {"hearth_nb.channels.telegram"},
}


def _modules() -> list[str]:
    names = ["hearth_nb"]
    for info in pkgutil.walk_packages(hearth_nb.__path__, prefix="hearth_nb."):
        names.append(info.name)
    return names


def test_action_fixture_module_removed_from_prod() -> None:
    assert not (_SRC / "browser" / "action_fixture.py").exists()
    assert importlib.util.find_spec("hearth_nb.browser.action_fixture") is None
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("hearth_nb.browser.action_fixture")


def test_no_prod_module_exports_approval_proof_helper() -> None:
    offenders = []
    for name in _modules():
        try:
            module = importlib.import_module(name)
        except Exception:  # optional platform deps (macOS-only) may fail to import on CI
            continue
        for attr in _FORBIDDEN_NAMES:
            if hasattr(module, attr):
                offenders.append(f"{name}.{attr}")
    assert offenders == []


def test_no_prod_source_defines_or_references_approval_proof_helper() -> None:
    offenders = []
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            hit = (
                (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in _FORBIDDEN_NAMES)
                or (isinstance(node, ast.Name) and node.id in _FORBIDDEN_NAMES)
                or (isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_NAMES)
                or (isinstance(node, ast.alias) and (node.name.split(".")[-1] in _FORBIDDEN_NAMES
                                                     or node.asname in _FORBIDDEN_NAMES))
                or (isinstance(node, ast.Constant) and node.value == "telegram_approval_proof")
            )
            if hit:
                offenders.append(str(path.relative_to(_SRC)))
    assert offenders == []


def _module_name(path: Path) -> str:
    rel = path.relative_to(_SRC).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["hearth_nb", *parts])


def test_only_real_telegram_path_binds_sender_proof_contextvars() -> None:
    """Keep proof binders on their production paths, with callback proof local to its handler."""
    unexpected = set()
    seen = {var: set() for var in _PROOF_SETTERS}
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        module = _module_name(path)
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        aliases = {
            node.asname: node.name for node in ast.walk(tree)
            if isinstance(node, ast.alias) and node.asname and node.name in _PROOF_SETTERS
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or node.attr != "set":
                continue
            receiver = node.value
            if isinstance(receiver, ast.Name):
                var = aliases.get(receiver.id, receiver.id)
            elif isinstance(receiver, ast.Attribute):
                var = receiver.attr
            else:
                continue
            if var not in _PROOF_SETTERS:
                continue
            seen[var].add(module)
            if module not in _PROOF_SETTERS[var]:
                unexpected.add(f"{module}:{node.lineno} sets {var}")
            if var == "_TELEGRAM_CALLBACK_PROOF":
                child, scope = node, parents[node]
                while not isinstance(scope, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    child, scope = scope, parents[scope]
                owner = parents.get(scope)
                if not (isinstance(scope, ast.AsyncFunctionDef) and scope.name == "_on_callback_query"
                        and child in scope.body and isinstance(owner, ast.ClassDef)
                        and owner.name == "HearthTelegramChannel" and parents.get(owner) is tree):
                    unexpected.add(f"{module}:{node.lineno} sets {var} outside the callback handler")
    assert unexpected == set(), sorted(unexpected)
    # Sanity: the scan actually finds the real binders (guards against a vacuous pass).
    assert all(seen[var] for var in _PROOF_SETTERS), seen


def test_eval_helper_lives_in_hearth_nb_dev() -> None:
    module = importlib.import_module("hearth_nb_dev.eval.action_fixture")
    assert callable(module.telegram_approval_proof)
    assert "hearth_nb_dev" in Path(module.__file__).parts
