"""HEA-348: hearth_nb prod package has no telegram_approval_proof / proof-forging helper."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import pkgutil
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from textwrap import dedent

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


def _enclosing_scope(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> tuple[ast.AST, ast.AST]:
    child, scope = node, parents[node]
    while not isinstance(scope, ast.Module):
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and child in scope.body:
            break
        if isinstance(scope, ast.Lambda) and child is scope.body:
            break
        # Defaults and decorators use the enclosing scope. Parameters bind in the function.
        if isinstance(node, ast.arg) and isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            break
        child, scope = scope, parents[scope]
    return child, scope


def _proof_vars(receiver: ast.expr, lookup: Callable[[str], set[str]]) -> set[str]:
    if isinstance(receiver, ast.Name):
        return lookup(receiver.id)
    if isinstance(receiver, ast.Attribute) and receiver.attr in _PROOF_SETTERS:
        return {receiver.attr}
    if isinstance(receiver, ast.NamedExpr):
        return _proof_vars(receiver.value, lookup)
    if (
        isinstance(receiver, ast.Call)
        and isinstance(receiver.func, ast.Name)
        and receiver.func.id == "getattr"
        and len(receiver.args) >= 2
        and isinstance(name := receiver.args[1], ast.Constant)
        and isinstance(name.value, str)
        and name.value in _PROOF_SETTERS
    ):
        return {name.value}
    return set()


def _proof_setter_findings(source: str, module: str) -> tuple[set[str], set[str]]:
    """Return proof variables with setter references and any policy violations."""
    tree = ast.parse(source, filename=module)
    nodes = list(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    aliases: dict[ast.AST, dict[str, set[str]]] = defaultdict(dict)
    declarations: dict[ast.AST, dict[str, ast.Global | ast.Nonlocal]] = defaultdict(dict)
    renamed_imports: dict[ast.AST, set[str]] = defaultdict(set)

    def binding_scope(scope: ast.AST, name: str) -> ast.AST:
        while scope is not tree:
            declaration = declarations.get(scope, {}).get(name)
            if isinstance(declaration, ast.Global):
                return tree
            if declaration is None and name in aliases[scope]:
                return scope
            _, scope = _enclosing_scope(scope, parents)
            # A method or nested class does not close over a class namespace.
            while isinstance(scope, ast.ClassDef):
                _, scope = _enclosing_scope(scope, parents)
        return tree

    def proof_vars(receiver: ast.expr, scope: ast.AST) -> set[str]:
        def lookup(name: str) -> set[str]:
            owner = binding_scope(scope, name)
            found = set(aliases[owner].get(name, set()))
            # Match main: a name spelled like a proof variable stays tracked even if a
            # parameter or local binding shadows it, unless it is only an import
            # renamed from another proof variable (then the import target wins).
            if name in _PROOF_SETTERS and name not in renamed_imports.get(owner, ()):
                found.add(name)
            return found

        return _proof_vars(receiver, lookup)

    assignments = []
    for node in nodes:
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            _, scope = _enclosing_scope(node, parents)
            if scope is not tree:
                declarations[scope].update(dict.fromkeys(node.names, node))
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _, scope = _enclosing_scope(node, parents)
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                if isinstance(node, ast.ImportFrom) and alias.name in _PROOF_SETTERS:
                    aliases[scope].setdefault(name, set()).add(alias.name)
                    if alias.asname and alias.asname != alias.name:
                        renamed_imports[scope].add(name)
                elif not isinstance(scope, ast.ClassDef):
                    aliases[scope].setdefault(name, set())
        if isinstance(node, ast.arg) or (isinstance(node, ast.ExceptHandler) and node.name):
            _, scope = _enclosing_scope(node, parents)
            name = node.arg if isinstance(node, ast.arg) else node.name
            if not isinstance(scope, ast.ClassDef):
                aliases[scope].setdefault(name, set())
        if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
                and isinstance(parents[node], (ast.For, ast.AsyncFor, ast.withitem))):
            _, scope = _enclosing_scope(node, parents)
            if not isinstance(scope, ast.ClassDef):
                aliases[scope].setdefault(node.id, set())
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    _, scope = _enclosing_scope(node, parents)
                    if target.id in _PROOF_SETTERS:
                        aliases[scope].setdefault(target.id, set()).add(target.id)
                    elif not isinstance(scope, ast.ClassDef):
                        aliases[scope].setdefault(target.id, set())
                    assignments.append((scope, target.id, node.value))

    # Parameter defaults are evaluated in the enclosing scope, so a default that
    # names a tracked alias binds that alias to the parameter inside the function.
    defaults = []
    for node in nodes:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        positional = [*node.args.posonlyargs, *node.args.args]
        paired = list(zip(positional[len(positional) - len(node.args.defaults):], node.args.defaults))
        paired += [(arg, default) for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults)
                   if default is not None]
        if not paired:
            continue
        _, outer = _enclosing_scope(node, parents)
        while isinstance(outer, ast.ClassDef):
            _, outer = _enclosing_scope(outer, parents)
        defaults += [(node, outer, arg.arg, default) for arg, default in paired]

    # Imports and other bindings made through declarations belong to their owner.
    for scope, names in declarations.items():
        for name in names:
            bound = aliases[scope].pop(name, None)
            if bound is not None:
                aliases[binding_scope(scope, name)].setdefault(name, set()).update(bound)

    # Resolve simple assignment chains in each lexical scope. Keep possible proof
    # bindings across branches so a later assignment cannot hide a setter.
    changed = True
    while changed:
        changed = False
        for scope, name, value in assignments:
            found = proof_vars(value, scope)
            if found:
                owner = binding_scope(scope, name) if name in declarations.get(scope, {}) else scope
                bound = aliases[owner].setdefault(name, set())
                if not found.issubset(bound):
                    bound.update(found)
                    changed = True

    changed = True
    while changed:
        changed = False
        for function, outer, name, default in defaults:
            found = proof_vars(default, outer)
            if found:
                bound = aliases[function].setdefault(name, set())
                if not found.issubset(bound):
                    bound.update(found)
                    changed = True

    seen = set()
    unexpected = set()
    for node in nodes:
        if not isinstance(node, ast.Attribute) or node.attr != "set":
            continue
        child, scope = _enclosing_scope(node, parents)
        for var in proof_vars(node.value, scope):
            seen.add(var)
            if module not in _PROOF_SETTERS[var]:
                unexpected.add(f"{module}:{node.lineno} sets {var}")
            if var == "_TELEGRAM_CALLBACK_PROOF":
                owner = parents.get(scope)
                if not (isinstance(scope, ast.AsyncFunctionDef) and scope.name == "_on_callback_query"
                        and child in scope.body and isinstance(owner, ast.ClassDef)
                        and owner.name == "HearthTelegramChannel" and parents.get(owner) is tree):
                    unexpected.add(f"{module}:{node.lineno} sets {var} outside the callback handler")
    return seen, unexpected


def test_only_real_telegram_path_binds_sender_proof_contextvars() -> None:
    """Keep proof binders on their production paths, with callback proof local to its handler."""
    unexpected = set()
    seen = {var: set() for var in _PROOF_SETTERS}
    for path in sorted(_SRC.rglob("*.py")):
        module = _module_name(path)
        bound, violations = _proof_setter_findings(path.read_text(encoding="utf-8"), module)
        for var in bound:
            seen[var].add(module)
        unexpected.update(violations)
    assert unexpected == set(), sorted(unexpected)
    # Sanity: the scan actually finds the real binders (guards against a vacuous pass).
    assert all(seen[var] for var in _PROOF_SETTERS), seen


@pytest.mark.parametrize(
    "source",
    [
        "_APPROVAL_USER_ID.set(user)",
        "approvals._APPROVAL_USER_ID.set(user)",
        "hearth_nb.approvals._APPROVAL_USER_ID.set(user)",
        "from hearth_nb.approvals import _APPROVAL_USER_ID as x\nx.set(user)",
        "from .approvals import _APPROVAL_USER_ID as x\nx.set(user)",
        "import hearth_nb.approvals as m\nm._APPROVAL_USER_ID.set(user)",
        "def bind():\n    x = _APPROVAL_USER_ID\n    x.set(user)",
        "first: ContextVar = approvals._APPROVAL_USER_ID\nsecond = first\nsecond.set(user)",
        "((_APPROVAL_USER_ID)).set(user)",
        "getattr(approvals, '_APPROVAL_USER_ID').set(user)",
        "x = getattr(approvals, '_APPROVAL_USER_ID')\nx.set(user)",
        "(x := _APPROVAL_USER_ID).set(user)",
        "setter = _APPROVAL_USER_ID.set",
        "x = _APPROVAL_USER_ID\ndef bind(x=x.set(user)): pass",
        "x = _APPROVAL_USER_ID\ndef bind():\n    global x\n    if reset:\n        x = other_var\n    x.set(user)",
        dedent("""\
            x = _APPROVAL_USER_ID
            def outer(x):
                def inner():
                    global x
                    x.set(user)"""),
        dedent("""\
            def outer():
                x = other_var
                def inner():
                    nonlocal x
                    x = _APPROVAL_USER_ID
                x.set(user)"""),
        "x = _APPROVAL_USER_ID\nclass Binder:\n    x = x\n    x.set(user)",
        "from hearth_nb.approvals import _APPROVAL_USER_ID as proof\ndef bind(proof=proof):\n    proof.set(user)",
        "def bind(_APPROVAL_USER_ID):\n    _APPROVAL_USER_ID.set(user)",
        "def bind(_APPROVAL_USER_ID=None):\n    _APPROVAL_USER_ID.set(user)",
        "proof = _APPROVAL_USER_ID\ndef bind(x=proof):\n    x.set(user)",
        "proof = _APPROVAL_USER_ID\ndef bind(*, x=proof):\n    x.set(user)",
        "def outer():\n    proof = _APPROVAL_USER_ID\n    def bind(proof=proof):\n        proof.set(user)",
    ],
)
def test_proof_setter_findings_detect_aliases(source: str) -> None:
    module = "hearth_nb.other"
    seen, violations = _proof_setter_findings(source, module)
    assert seen == {"_APPROVAL_USER_ID"}
    assert violations == {f"{module}:{len(source.splitlines())} sets _APPROVAL_USER_ID"}


def test_proof_setter_findings_prefer_import_target_over_alias_name() -> None:
    source = "from hearth_nb.approvals import _TELEGRAM_REPLY_IDS as _APPROVAL_USER_ID\n_APPROVAL_USER_ID.set(ids)"
    assert _proof_setter_findings(source, "hearth_nb.channels.telegram") == ({"_TELEGRAM_REPLY_IDS"}, set())
    assert _proof_setter_findings(source, "hearth_nb.approvals") == (
        {"_TELEGRAM_REPLY_IDS"}, {"hearth_nb.approvals:2 sets _TELEGRAM_REPLY_IDS"},
    )


def test_proof_setter_findings_preserve_possible_bindings_after_reassignment() -> None:
    source = dedent("""\
        from hearth_nb.approvals import _TELEGRAM_REPLY_IDS as _APPROVAL_USER_ID
        if checking_user:
            _APPROVAL_USER_ID = approvals._APPROVAL_USER_ID
        _APPROVAL_USER_ID.set(value)
        """)
    assert _proof_setter_findings(source, "hearth_nb.approvals") == (
        {"_APPROVAL_USER_ID", "_TELEGRAM_REPLY_IDS"}, {"hearth_nb.approvals:4 sets _TELEGRAM_REPLY_IDS"},
    )


@pytest.mark.parametrize(
    "source",
    [
        "other_var.set(user)",
        "some_set.add(user)",
        "values['_APPROVAL_USER_ID'] = user",
        "getattr(approvals, 'other_var').set(user)",
        "from somewhere import other_var as x\nx.set(user)",
        "x = other_var\nx.set(user)",
        "def first():\n    x = _APPROVAL_USER_ID\ndef second():\n    x = other_var\n    x.set(user)",
        "x = _APPROVAL_USER_ID\ndef bind(x):\n    x.set(user)",
        "x = _APPROVAL_USER_ID\ndef bind():\n    x = other_var\n    x.set(user)",
        dedent("""\
            x = other_var
            def outer():
                x = _APPROVAL_USER_ID
                def inner():
                    global x
                    x.set(user)"""),
        "x = _APPROVAL_USER_ID\ndef bind():\n    for x in values:\n        x.set(user)",
        "x = _APPROVAL_USER_ID\ndef bind():\n    with other_var as x:\n        x.set(user)",
        "x = _APPROVAL_USER_ID\ndef bind():\n    try:\n        run()\n    except Error as x:\n        x.set(user)",
    ],
)
def test_proof_setter_findings_ignore_unrelated_calls_and_writes(source: str) -> None:
    assert _proof_setter_findings(source, "hearth_nb.other") == (set(), set())


def test_proof_setter_findings_preserve_callback_scope() -> None:
    source = dedent("""\
        from hearth_nb.approvals import _TELEGRAM_CALLBACK_PROOF as callback_proof

        class HearthTelegramChannel:
            async def _on_callback_query(self):
                x = callback_proof
                x.set(proof)

                def nested():
                    x.set(proof)

            async def other_handler(self):
                callback_proof.set(proof)
        """)
    seen, violations = _proof_setter_findings(source, "hearth_nb.channels.telegram")
    assert seen == {"_TELEGRAM_CALLBACK_PROOF"}
    assert violations == {
        "hearth_nb.channels.telegram:9 sets _TELEGRAM_CALLBACK_PROOF outside the callback handler",
        "hearth_nb.channels.telegram:12 sets _TELEGRAM_CALLBACK_PROOF outside the callback handler",
    }


def test_eval_helper_lives_in_hearth_nb_dev() -> None:
    module = importlib.import_module("hearth_nb_dev.eval.action_fixture")
    assert callable(module.telegram_approval_proof)
    assert "hearth_nb_dev" in Path(module.__file__).parts
