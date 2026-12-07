"""Cutover guard (PR0): hearth_daemon freeze + cutover size exemption."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci-cutover-guard.py"
_spec = importlib.util.spec_from_file_location("ci_cutover_guard", _SCRIPT)
guard = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["ci_cutover_guard"] = guard
_spec.loader.exec_module(guard)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "src/hearth_daemon").mkdir(parents=True)
    body = "\n".join(f"line_{i} = {i}" for i in range(600)) + "\n"
    (tmp_path / "src/hearth_daemon/big.py").write_text(body)
    (tmp_path / "src/hearth_daemon/small.py").write_text("x = 1\n")
    (tmp_path / "other.py").write_text("y = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def _commit(repo: Path) -> tuple[str, str]:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    return _git(repo, "rev-parse", "HEAD~1"), _git(repo, "rev-parse", "HEAD")


def test_outside_daemon_ok_without_label(repo: Path) -> None:
    (repo / "other.py").write_text("y = 2\n")
    base, head = _commit(repo)
    rc, msgs = guard.evaluate(guard.summarize(repo, base, head), set())
    assert rc == 0 and any("no hearth_daemon changes" in m for m in msgs)


def test_daemon_edit_fails_without_label(repo: Path) -> None:
    (repo / "src/hearth_daemon/small.py").write_text("x = 2\n")
    base, head = _commit(repo)
    rc, msgs = guard.evaluate(guard.summarize(repo, base, head), set())
    assert rc == 1 and any("FREEZE: FAIL" in m for m in msgs)


def test_daemon_edit_ok_with_label(repo: Path) -> None:
    (repo / "src/hearth_daemon/small.py").write_text("x = 2\n")
    base, head = _commit(repo)
    rc, _ = guard.evaluate(guard.summarize(repo, base, head), {"cutover"})
    assert rc == 0


def test_move_out_is_exempt_from_size_under_label(repo: Path) -> None:
    (repo / "dev/src/hearth_dev").mkdir(parents=True)
    _git(repo, "mv", "src/hearth_daemon/big.py", "dev/src/hearth_dev/big.py")
    base, head = _commit(repo)
    s = guard.summarize(repo, base, head)
    assert s.rename_lines >= 590 and s.mostly_moves
    rc, msgs = guard.evaluate(s, {"cutover"})
    assert rc == 0 and any("EXEMPT" in m for m in msgs)
    rc2, msgs2 = guard.evaluate(s, set())
    assert rc2 == 1 and any("OVER the size rule" in m for m in msgs2)


def test_delete_counts_as_move(repo: Path) -> None:
    _git(repo, "rm", "-q", "src/hearth_daemon/big.py")
    base, head = _commit(repo)
    s = guard.summarize(repo, base, head)
    assert s.delete_lines == 600 and s.mostly_moves


def test_large_new_code_not_exempt_even_with_label(repo: Path) -> None:
    (repo / "new.py").write_text("\n".join(f"z{i} = {i}" for i in range(500)) + "\n")
    base, head = _commit(repo)
    rc, msgs = guard.evaluate(guard.summarize(repo, base, head), {"cutover"})
    assert rc == 0 and any("OVER: the 'cutover' exemption" in m for m in msgs)
