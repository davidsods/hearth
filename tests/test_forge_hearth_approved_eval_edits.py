"""Operator approval permits exact eval edits within the ticket's scope."""

from argparse import Namespace
import importlib.util
from pathlib import Path
import subprocess
import sys

import pytest


GATE = Path(__file__).resolve().parents[1] / "scripts/forge-hearth.py"
APPROVED = "evals/features/approved.yaml"
OTHER = "hearth-nb/evals/unapproved.yaml"
BASELINES = ("evals/baselines/sample.json", "hearth-nb/evals/baselines/sample.json")
DATASET_HOLD = "existing eval datasets and baselines are outside the approved scope"
INVALID_APPROVAL = "approved eval edits may only name non-baseline eval datasets"


@pytest.fixture
def gate(monkeypatch):
    spec = importlib.util.spec_from_file_location("forge_hearth_approved_eval_edits", GATE)
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    monkeypatch.setattr(gate, "acquire_build", lambda paths, stack: 0)
    monkeypatch.setattr(gate, "preflight", lambda paths, item: 0)
    return gate


@pytest.fixture
def checkout(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.name", "Forge test")
    git("config", "user.email", "forge-test@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", str(tmp_path / "no-hooks"))
    for path in (APPROVED, OTHER):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("cases: []\n")
    git("add", "--all")
    git("commit", "-qm", "Base datasets")
    git("update-ref", "refs/remotes/origin/main", "HEAD")

    def edit(*paths):
        for path in paths:
            target = tmp_path / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("cases: [example]\n")
        git("add", "--all")
        git("commit", "-qm", "Dataset edits")

    return tmp_path, edit


def dispatch_check(gate, monkeypatch, cwd, paths, *options):
    monkeypatch.setattr(sys, "argv", [str(GATE), "dispatch", "--check", "--item", "hea-842",
                                     "--checkout", str(cwd), "--safety", "normal", "--paths", *paths, *options])
    return gate.main()


def diff_args(cwd, paths, approved=(), operator_paths=()):
    return Namespace(checkout=cwd, item="hea-842", base="origin/main", head="HEAD", paths=paths,
                     approved_eval_edits=approved, operator_paths=operator_paths)


def test_dispatch_check_requires_explicit_approval(gate, monkeypatch, checkout, capsys):
    cwd, _ = checkout
    assert dispatch_check(gate, monkeypatch, cwd, [APPROVED]) == 1
    assert capsys.readouterr().err == f"HOLD: {DATASET_HOLD}\n"
    assert dispatch_check(gate, monkeypatch, cwd, [APPROVED], "--approved-eval-edits", APPROVED) == 0
    assert "Dispatch gate passed" in capsys.readouterr().out
    assert dispatch_check(gate, monkeypatch, cwd, [APPROVED, OTHER], "--approved-eval-edits", APPROVED) == 1
    assert capsys.readouterr().err == f"HOLD: {DATASET_HOLD}\n"


def test_dispatch_approval_does_not_expand_recorded_scope(gate, monkeypatch, checkout, capsys):
    cwd, _ = checkout
    record = cwd / ".factory/fixes/hea-842.json"
    record.parent.mkdir(parents=True)
    record.write_text(f'{{"paths": ["{APPROVED}"]}}')
    assert dispatch_check(gate, monkeypatch, cwd, ["feature.py"], "--approved-eval-edits", APPROVED) == 1
    assert "do not cover the Forge item's recorded paths" in capsys.readouterr().err


def test_diff_requires_approval_for_every_existing_dataset(gate, checkout):
    cwd, edit = checkout
    edit(APPROVED)
    with pytest.raises(gate.Hold, match=f"^{DATASET_HOLD}$"):
        gate.guard_diff(diff_args(cwd, [APPROVED]))
    assert gate.guard_diff(diff_args(cwd, [APPROVED], [APPROVED])) == ({APPROVED: 2}, 2)
    edit(OTHER)
    with pytest.raises(gate.Hold, match=f"^{DATASET_HOLD}$"):
        gate.guard_diff(diff_args(cwd, [APPROVED, OTHER], [APPROVED]))


def test_diff_approval_does_not_expand_scope(gate, checkout):
    cwd, edit = checkout
    edit(APPROVED)
    with pytest.raises(gate.Hold, match="^actual changes include paths outside the approved scope$"):
        gate.guard_diff(diff_args(cwd, ["feature.py"], [APPROVED]))
    assert gate.guard_diff(diff_args(cwd, ["feature.py"], [APPROVED], [APPROVED])) == ({APPROVED: 2}, 2)


@pytest.mark.parametrize("path", BASELINES)
def test_even_new_baselines_are_blocked_with_or_without_approval(gate, monkeypatch, checkout, capsys, path):
    cwd, edit = checkout
    edit(path)
    with pytest.raises(gate.Hold, match=f"^{DATASET_HOLD}$"):
        gate.guard_diff(diff_args(cwd, [path]))
    with pytest.raises(gate.Hold, match=f"^{INVALID_APPROVAL}$"):
        gate.guard_diff(diff_args(cwd, [path], [path]))
    assert dispatch_check(gate, monkeypatch, cwd, [path], "--approved-eval-edits", path) == 1
    assert capsys.readouterr().err == f"HOLD: {INVALID_APPROVAL}\n"


@pytest.mark.parametrize("command, options", [
    ("dispatch", ["--check"]),
    ("review", ["--base", "origin/main", "--round", "1", "--review-head", "HEAD", "--result", "CLEAN"]),
    ("verify", ["--base", "origin/main", "--merge-sha", "merge", "--verified-sha", "verified", "--proof", "proof.json"]),
])
def test_cli_subcommands_validate_approval_before_dispatching(gate, monkeypatch, capsys, command, options):
    invoked = []
    monkeypatch.setattr(gate, command, invoked.append)
    argv = [str(GATE), command, "--item", "hea-842", "--safety", "normal", "--paths", APPROVED,
            *options, "--approved-eval-edits"]
    monkeypatch.setattr(sys, "argv", [*argv, "feature.py"])
    assert gate.main() == 1
    assert capsys.readouterr().err == f"HOLD: {INVALID_APPROVAL}\n"
    assert not invoked
    monkeypatch.setattr(sys, "argv", [*argv, APPROVED])
    assert gate.main() == 0
    assert invoked[0].approved_eval_edits == [APPROVED]


def test_direct_eval_check_validates_approval_even_without_eval_changes(gate):
    assert gate.check_approved_eval_edits([]) == ()
    with pytest.raises(gate.Hold, match=f"^{INVALID_APPROVAL}$"):
        gate.check_new_evals(None, ["feature.py"], approved_eval_edits=["feature.py"])
