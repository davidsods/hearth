"""Forge dispatch, exact-head merge, and verification policy."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys

import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "forge"
GATE = ROOT / "scripts" / "forge-hearth.py"


def _gate():
    spec = importlib.util.spec_from_file_location("forge_hearth", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _path_with_forge(tmp_path, source):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    target = bindir / "forge"
    shutil.copy(source, target)
    target.chmod(0o755)
    env = os.environ.copy()
    env.pop("HEARTH_FORGE_DISPATCH", None)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    found = shutil.which("forge", path=env["PATH"])
    assert found is not None
    assert Path(found).resolve() == target.resolve()
    return env


def test_native_forge_work_is_refused_and_names_dispatch(tmp_path):
    # PATH lookup, not a direct call to scripts/forge. The temp PATH holds the repo hook.
    env = _path_with_forge(tmp_path, WRAPPER)
    result = subprocess.run(
        ["forge", "work", "hea-605", "--tool", "codex"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 2
    assert "scripts/forge-hearth.py dispatch" in result.stderr
    assert "Refusing native" in result.stderr


def test_path_lookup_of_an_unguarded_forge_does_not_refuse(tmp_path):
    # Old behavior: PATH finds a forge that starts work without the dispatch marker.
    stub = tmp_path / "unguarded-forge"
    stub.write_text("#!/bin/sh\necho started-work\nexit 0\n")
    stub.chmod(0o755)
    env = _path_with_forge(tmp_path, stub)
    result = subprocess.run(
        ["forge", "work", "hea-605", "--tool", "codex"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0
    assert "started-work" in result.stdout
    assert "Refusing native" not in result.stderr


def test_browser_routing_files_classify_as_safety():
    gate = _gate()
    for name in (
        "hearth-nb/src/hearth_nb/browser/plain_open.py",
        "hearth-nb/src/hearth_nb/browser/form_post.py",
        "hearth-nb/src/hearth_nb/browser/runtime.py",
        "hearth-nb/src/hearth_nb/browser/profile.py",
        "hearth-nb/src/hearth_nb/browser/sign_in.py",
        "hearth-nb/src/hearth_nb/browser/handoff.py",
    ):
        assert gate.is_safety([name]), name


def test_non_safety_merge_gate_is_enabled(monkeypatch, tmp_path):
    gate = _gate()
    monkeypatch.setattr(gate, "policy_directory", lambda: tmp_path)
    calls = []

    def fake_read(command, cwd=None):
        calls.append(command)
        return b""

    def fake_github(*args):
        if args[:2] == ("pr", "view"):
            return {
                "state": "OPEN",
                "isDraft": False,
                "isCrossRepository": False,
                "baseRefName": "main",
                "headRefOid": "a" * 40,
                "headRefName": "fix/hea-605",
                "files": [{"path": "HearthApp/Hearth/MacDebug.swift"}],
            }
        raise AssertionError(args)

    monkeypatch.setattr(gate, "read", fake_read)
    monkeypatch.setattr(gate, "github", fake_github)
    args = type("Args", (), {"safety": "normal", "pr": 836, "item": "hea-605", "execute": True})()
    gate.merge(args, ["HearthApp/Hearth/MacDebug.swift"], "a" * 40)
    assert any(command[:3] == ["gh", "auth", "status"] for command in calls)
    assert any(len(command) >= 2 and command[0] == "bash" and str(command[1]).endswith("ci-check-sha.sh") for command in calls)
    assert any(command[:3] == ["gh", "pr", "merge"] and "--match-head-commit" in command for command in calls)


def test_findings_stays_sticky_across_later_commits(tmp_path, monkeypatch):
    gate = _gate()
    ledger_dir = tmp_path
    monkeypatch.setattr(gate, "policy_directory", lambda: ledger_dir)
    head_a = "a" * 40
    head_b = "b" * 40
    ledger = ledger_dir / "review-rounds-hea-605.json"
    ledger.write_text(
        '[{"round": 1, "result": "FINDINGS", "head": "' + head_a + '"},'
        '{"round": 2, "result": "FINDINGS", "head": "' + head_b + '"}]'
    )
    monkeypatch.setattr(gate, "guard_diff", lambda args: (["HearthApp/Hearth/MacDebug.swift"], 1))
    monkeypatch.setattr(gate, "read", lambda command, cwd=None: head_a.encode())
    args = type("Args", (), {
        "round": 3,
        "item": "hea-605",
        "review_head": head_a,
        "result": "CLEAN",
        "head": head_a,
        "checkout": tmp_path,
        "safety": "normal",
        "pr": None,
        "execute": False,
    })()
    try:
        gate.review(args)
    except gate.Hold as error:
        assert "FINDINGS verdict is recorded for this head" in str(error)
    else:
        raise AssertionError("CLEAN replaced a FINDINGS verdict recorded earlier for this head")
    saved = ledger.read_text()
    assert "FINDINGS" in saved
    assert saved.count("CLEAN") == 0


def test_review_continues_past_four_with_sequential_exact_head_rounds(tmp_path, monkeypatch):
    gate = _gate()
    monkeypatch.setattr(gate, "policy_directory", lambda: tmp_path)
    monkeypatch.setattr(gate, "guard_diff", lambda args: (["hearth-nb/src/example.py"], 1))
    head = ""
    monkeypatch.setattr(gate, "read", lambda command, cwd=None: head.encode())

    def review(round_number, result):
        gate.review(argparse.Namespace(round=round_number, result=result, item="hea-605", pr=None,
                                       review_head=head, head=head, checkout=tmp_path, execute=False))

    for round_number in range(1, 7):
        head = str(round_number) * 40
        with pytest.raises(gate.Hold, match=f"round {round_number} was not CLEAN"):
            review(round_number, "FINDINGS")
    with pytest.raises(gate.Hold, match="FINDINGS verdict is recorded"):
        review(7, "CLEAN")
    head = "a" * 40
    with pytest.raises(gate.Hold, match="review round must be 7"):
        review(8, "CLEAN")
    review(7, "CLEAN")
    review(7, "CLEAN")  # A merge retry can reuse the existing exact-head CLEAN.
    rows = json.loads((tmp_path / "review-rounds-hea-605.json").read_text())
    assert [row["round"] for row in rows] == list(range(1, 8))
    assert rows[-1] == {"round": 7, "result": "CLEAN", "head": head}


def test_verify_lookup_requires_source_repo_and_pr_head(monkeypatch, tmp_path):
    gate = _gate()
    guarded = "c" * 40
    merge_sha = "d" * 40
    proof = tmp_path / "proof.json"
    proof.write_text('{"merge_sha": "' + merge_sha + '", "sha": "' + merge_sha + '", "model": "qwen4:35b-a3b", "feature_eval_pass": true, "focused_pytest_pass": true}')

    def fake_read(command, cwd=None):
        if command[:2] == ["git", "rev-parse"]:
            return guarded.encode()
        if command[:3] == ["git", "diff", "--no-renames"]:
            return b"HearthApp/Hearth/MacDebug.swift\n"
        return b""

    monkeypatch.setattr(gate, "guard_diff", lambda args: (["HearthApp/Hearth/MacDebug.swift"], 1))
    monkeypatch.setattr(gate, "read", fake_read)

    cases = [
        {"headRefOid": guarded, "isCrossRepository": True},
        {"headRefOid": "e" * 40, "isCrossRepository": False},
    ]

    def fork_list(*args):
        case = cases[0]
        return [{
            "number": 1,
            "headRefName": "fix/hea-605",
            "headRefOid": case["headRefOid"],
            "isCrossRepository": case["isCrossRepository"],
            "mergeCommit": {"oid": merge_sha},
        }]

    monkeypatch.setattr(gate, "github", fork_list)
    args = type("Args", (), {
        "item": "hea-605",
        "head": guarded,
        "checkout": tmp_path,
        "merge_sha": merge_sha,
        "verified_sha": merge_sha,
        "proof": proof,
        "release": False,
        "telegram": False,
    })()
    for index in range(2):
        cases[0] = cases[index]
        try:
            gate.verify(args)
        except gate.Hold as error:
            assert "own merged PR" in str(error)
        else:
            raise AssertionError("verification accepted a fork PR or a different PR head")


def test_review_merge_requires_clean_and_green_ci(tmp_path, monkeypatch):
    gate = _gate()
    monkeypatch.setattr(gate, "policy_directory", lambda: tmp_path)
    head = "a" * 40
    monkeypatch.setattr(gate, "guard_diff", lambda args: (["HearthApp/Hearth/MacDebug.swift"], 1))
    calls = []
    ci_ok = {"ok": True}

    def fake_read(command, cwd=None):
        calls.append(command)
        if command[:2] == ["git", "rev-parse"]:
            return head.encode()
        if command[:2] == ["bash", str(gate.ROOT / "scripts/ci-check-sha.sh")]:
            assert command[2] == head
            if not ci_ok["ok"]:
                raise gate.Hold("CI is not green")
        return b""

    def fake_github(*args):
        if args[:2] == ("pr", "view"):
            return {
                "state": "OPEN",
                "isDraft": False,
                "isCrossRepository": False,
                "baseRefName": "main",
                "headRefOid": head,
                "headRefName": "fix/hea-605",
                "files": [{"path": "HearthApp/Hearth/MacDebug.swift"}],
            }
        raise AssertionError(args)

    monkeypatch.setattr(gate, "read", fake_read)
    monkeypatch.setattr(gate, "github", fake_github)

    def args(result):
        return type("Args", (), {
            "round": 1,
            "item": "hea-605",
            "review_head": head,
            "result": result,
            "head": "HEAD",
            "checkout": tmp_path,
            "safety": "normal",
            "pr": 836,
            "execute": True,
            "paths": ["HearthApp/Hearth/MacDebug.swift"],
            "base": "origin/main",
        })()

    try:
        gate.review(args("FINDINGS"))
    except gate.Hold:
        pass
    else:
        raise AssertionError("a FINDINGS review merged")
    assert not any(command[:3] == ["gh", "pr", "merge"] for command in calls)

    ledger = tmp_path / "review-rounds-hea-605.json"
    if ledger.exists():
        ledger.unlink()
    ci_ok["ok"] = False
    calls.clear()
    try:
        gate.review(args("CLEAN"))
    except gate.Hold as error:
        assert "CI is not green" in str(error)
    else:
        raise AssertionError("failed CI did not block the merge")
    assert any(command[:2] == ["bash", str(gate.ROOT / "scripts/ci-check-sha.sh")] and command[2] == head for command in calls)
    assert not any(command[:3] == ["gh", "pr", "merge"] for command in calls)

    if ledger.exists():
        ledger.unlink()
    ci_ok["ok"] = True
    calls.clear()
    gate.review(args("CLEAN"))
    assert any(command[:3] == ["gh", "pr", "merge"] and "--match-head-commit" in command and head in command for command in calls)


def test_settings_py_classifies_as_safety():
    gate = _gate()
    assert gate.is_safety(["hearth-nb/src/hearth_nb/settings.py"])


@pytest.mark.parametrize("test_path,existing", [
    ("tests/e2e/test_mail.py", True),
    ("tests/e2e/test_new.py", False),
    ("hearth-nb/tests/test_hea58_mail_read.py", False),
    ("hearth-nb-dev/src/hearth_nb_dev/eval/test_replay.py", False),
    ("hearth-nb-dev/src/hearth_nb_dev/eval/mail_fixture.py", True),
    ("tests/conftest.py", True),
    ("hearth-nb/tests/document_fixtures.py", True),
    ("tests/fixtures/roundtrip/sample.txt", True),
])
def test_gate_accepts_recorded_synthetic_test_and_fixture_changes(monkeypatch, tmp_path, test_path, existing):
    gate = _gate()
    case_path = "evals/features/hea696-new.yaml"
    changed = {"feature.py": 8, test_path: 20, case_path: 15}
    base_files = {test_path} if existing else set()
    main_files = set(base_files)
    head_files = set(changed)
    monkeypatch.setattr(gate, "actual_diff", lambda *args: changed)

    def read(command, cwd):
        assert command[:3] == ["git", "--literal-pathspecs", "ls-tree"]
        files = {"base": base_files, "head": head_files, "origin/main": main_files}[command[3]]
        return b"100644 blob sha\tfile\n" if command[-1] in files else b""

    monkeypatch.setattr(gate, "read", read)
    args = argparse.Namespace(checkout=tmp_path, base="base", head="head", item="hea-696",
                              paths=["feature.py", case_path, "spare1.py", "spare2.py", "spare3.py"],
                              fix_test_paths=[test_path])
    assert gate.guard_diff(args) == (changed, 23)

    args.fix_test_paths = []
    with pytest.raises(gate.Hold, match="outside the approved scope"):
        gate.guard_diff(args)
    args.fix_test_paths = [test_path]
    if gate.synthetic_scope_kind(test_path) == "fixture":
        changed[test_path] = None  # Binary synthetic fixtures do not count against product lines.
        assert gate.guard_diff(args) == (changed, 23)
        base_files.remove(test_path)
        with pytest.raises(gate.Hold, match="existing shared test fixtures"):
            gate.guard_diff(args)
        base_files.add(test_path)
    head_files.remove(test_path)
    with pytest.raises(gate.Hold, match="only synthetic tests"):
        gate.guard_diff(args)
    head_files.add(test_path)

    base_files.add(case_path)
    with pytest.raises(gate.Hold, match="existing eval datasets"):
        gate.guard_diff(args)
    base_files.remove(case_path)
    main_files.add(case_path)
    with pytest.raises(gate.Hold, match="existing eval datasets"):
        gate.guard_diff(args)
    main_files.remove(case_path)
    changed.update({path: 1 for path in args.paths if path.startswith("spare")})
    assert len(changed) == 6
    assert gate.guard_diff(args) == (changed, 26)
    with pytest.raises(gate.Hold, match="choose one to five paths"):
        gate.check_paths(changed)


def test_operator_scope_does_not_override_frozen_files_or_evals(monkeypatch, tmp_path):
    gate = _gate()
    approved = "hearth-nb/src/hearth_nb/__main__.py"
    changed = {"feature.py": 8, approved: 2}
    monkeypatch.setattr(gate, "actual_diff", lambda *args: changed)
    monkeypatch.setattr(gate, "read", lambda command, cwd: b"")
    args = argparse.Namespace(checkout=tmp_path, base="base", head="head", item="hea-689",
                              paths=["feature.py"], operator_paths=[approved])
    assert gate.guard_diff(args) == (changed, 10)

    for path, reason in (("src/hearth_daemon/agent.py", "frozen"),
                         ("evals/baselines/new.json", "existing eval datasets"),
                         ("hearth-nb-dev/src/hearth_nb_dev/eval/__main__.py", "only synthetic tests")):
        changed[path] = 2
        args.operator_paths = [approved, path] if "eval/__main__" not in path else [approved]
        args.fix_test_paths = [path]
        with pytest.raises(gate.Hold, match=reason):
            gate.guard_diff(args)
        del changed[path]


def test_newer_rename_does_not_miss_original_path(tmp_path, monkeypatch):
    gate = _gate()
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    original = repo / "feature.txt"
    original.write_text("one\n")
    git("add", "feature.txt")
    git("commit", "-q", "-m", "base")
    original.write_text("two\n")
    git("commit", "-q", "-am", "change feature")
    merge_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    git("mv", "feature.txt", "renamed.txt")
    git("commit", "-q", "-m", "rename feature")
    tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    git("update-ref", "refs/remotes/origin/main", tip)

    proof = tmp_path / "proof.json"
    proof.write_text(
        '{"merge_sha": "' + merge_sha + '", "sha": "' + merge_sha
        + '", "model": "qwen4:35b-a3b", "feature_eval_pass": true, "focused_pytest_pass": true}'
    )

    def fake_github(*args):
        return [{
            "number": 1,
            "headRefName": "fix/hea-605",
            "headRefOid": merge_sha,
            "isCrossRepository": False,
            "mergeCommit": {"oid": merge_sha},
        }]

    monkeypatch.setattr(gate, "github", fake_github)
    monkeypatch.setattr(gate, "guard_diff", lambda args: (["feature.txt"], 1))
    args = type("Args", (), {
        "item": "hea-605",
        "head": merge_sha,
        "base": "origin/main",
        "paths": ["feature.txt"],
        "checkout": repo,
        "merge_sha": merge_sha,
        "verified_sha": merge_sha,
        "proof": proof,
        "release": False,
        "telegram": False,
    })()
    try:
        gate.verify(args)
    except gate.Hold as error:
        assert "newer main commits touched" in str(error)
    else:
        raise AssertionError("verification missed the original path of a later rename")


SAFETY_FILE = "hearth-nb/src/hearth_nb/browser/runtime.py"
NORMAL_FILE = "HearthApp/Hearth/MacDebug.swift"


def _dispatch_args(tmp_path, paths, safety):
    return type("Args", (), {
        "item": "hea-605", "paths": paths, "safety": safety, "check": True,
        "checkout": tmp_path, "tool": "codex",
    })()


def _stub_dispatch_gates(gate, monkeypatch):
    reached = []
    monkeypatch.setattr(gate, "acquire_build", lambda paths, stack: reached.append("acquire"))
    monkeypatch.setattr(gate, "preflight", lambda paths, item: reached.append("preflight") or 0)

    def no_subprocess(*a, **k):
        raise AssertionError("dispatch --check must not launch Forge")

    monkeypatch.setattr(gate.subprocess, "run", no_subprocess)
    return reached


def _write_record(tmp_path, scope):
    import json
    record = tmp_path / ".factory" / "fixes" / "hea-605.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"scope": scope}))


@pytest.mark.parametrize(("safety", "canonical"), [
    ("normal", "normal"), ("safety", "safety"), ("architecture", "safety"),
])
def test_dispatch_safety_path_runs_regular_gates(tmp_path, monkeypatch, capsys, safety, canonical):
    gate = _gate()
    reached = _stub_dispatch_gates(gate, monkeypatch)
    _write_record(tmp_path, [SAFETY_FILE])
    dispatch = gate.dispatch

    def check_safety_and_dispatch(args):
        assert args.safety == canonical
        assert gate.is_safety([NORMAL_FILE], safety) is (canonical == "safety")
        assert gate.is_safety(args.paths, args.safety)
        dispatch(args)

    monkeypatch.setattr(gate, "dispatch", check_safety_and_dispatch)
    monkeypatch.setattr(sys, "argv", [str(GATE), "dispatch", "--item", "hea-605", "--paths", SAFETY_FILE,
                                     "--safety", safety, "--checkout", str(tmp_path), "--check"])
    assert gate.main() == 0
    assert reached == ["acquire", "preflight"]
    assert "Dispatch gate passed" in capsys.readouterr().out


def test_dispatch_requires_recorded_scope_coverage(tmp_path, monkeypatch):
    gate = _gate()
    reached = _stub_dispatch_gates(gate, monkeypatch)
    _write_record(tmp_path, [SAFETY_FILE])
    with pytest.raises(gate.Hold, match="recorded paths"):
        gate.dispatch(_dispatch_args(tmp_path, [NORMAL_FILE], "normal"))
    assert reached == []


def _ok_merge_stubs(gate, monkeypatch, tmp_path, files=(NORMAL_FILE,), branch="fix/hea-605"):
    monkeypatch.setattr(gate, "policy_directory", lambda: tmp_path)
    calls = []

    def fake_read(command, cwd=None):
        calls.append(command)
        return b""

    def fake_github(*a):
        return {"state": "OPEN", "isDraft": False, "isCrossRepository": False, "baseRefName": "main",
                "headRefOid": "a" * 40, "headRefName": branch, "files": [{"path": f} for f in files]}

    monkeypatch.setattr(gate, "read", fake_read)
    monkeypatch.setattr(gate, "github", fake_github)
    return calls


@pytest.mark.parametrize("safety", ["normal", "safety"])
def test_review_execute_merges_safety_path_with_legacy_marker(tmp_path, monkeypatch, safety):
    gate = _gate()
    head = "a" * 40
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path, files=(SAFETY_FILE,))
    read = gate.read
    monkeypatch.setattr(gate, "read", lambda command, cwd=None: (
        head.encode() if command[0] == "git" else read(command, cwd)))
    monkeypatch.setattr(gate, "guard_diff", lambda args: ({SAFETY_FILE: 1}, 1))
    (tmp_path / "safety-architecture-hea-605").touch()
    args = argparse.Namespace(round=1, item="hea-605", review_head=head, result="CLEAN", head="HEAD",
                              checkout=tmp_path, safety=safety, pr=836, execute=True,
                              paths=[SAFETY_FILE], base="origin/main")
    gate.review(args)
    assert any(c[:3] == ["gh", "pr", "merge"] and c[-2:] == ["--match-head-commit", head] for c in calls)


def test_merge_grok_branch_ignores_legacy_marker(tmp_path, monkeypatch):
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path, branch="cursor/hea-605-fix")
    (tmp_path / "safety-architecture-hea-605").touch()
    args = argparse.Namespace(pr=1, checkout=tmp_path, execute=True, item="hea-627")
    gate.merge(args, [NORMAL_FILE], "a" * 40, branch="cursor/hea-605-fix")
    assert any(c[:3] == ["gh", "pr", "merge"] for c in calls)


@pytest.mark.parametrize("item", [None, "nope"])
def test_merge_holds_when_item_slug_is_unknown(tmp_path, monkeypatch, item):
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path)
    args = argparse.Namespace(pr=1, checkout=tmp_path, execute=True, item=item)
    with pytest.raises(gate.Hold, match="item slug is unknown"):
        gate.merge(args, [NORMAL_FILE], "a" * 40)
    assert calls == []


def test_merge_checks_declared_branch_ownership(tmp_path, monkeypatch):
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path, branch="cursor/hea-605-fix")
    args = argparse.Namespace(pr=1, checkout=tmp_path, execute=True, item="hea-605")
    with pytest.raises(gate.Hold, match="owned Forge branch"):
        gate.merge(args, [NORMAL_FILE], "a" * 40)
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in calls)


def test_preflight_open_pr_cap_ignores_drafts(monkeypatch):
    gate = _gate()
    monkeypatch.setattr(gate, "read", lambda *args: b"")
    prs = [{"headRefName": f"fix/hea-{n}", "number": n, "title": "", "isDraft": n >= 5}
           for n in range(10)]
    monkeypatch.setattr(gate, "github", lambda *args: prs)
    assert gate.preflight([NORMAL_FILE], "hea-605") == 5
    prs[5]["isDraft"] = False
    with pytest.raises(gate.Hold, match="above the limit"):
        gate.preflight([NORMAL_FILE], "hea-605")


def test_shared_core_waits_only_for_ready_prs(monkeypatch):
    gate = _gate()
    monkeypatch.setattr(gate, "read", lambda *args: b"")
    path = "hearth-nb/src/hearth_nb/app.py"
    pr = {"headRefName": "fix/hea-100", "number": 100, "title": "HEA-100", "isDraft": True}
    fetched = []

    def github(*args):
        if args[:2] == ("pr", "list"):
            assert "isDraft" in args[args.index("--json") + 1].split(",")
            return [pr]
        fetched.append(args)
        return [[{"filename": path}]]

    monkeypatch.setattr(gate, "github", github)
    assert gate.preflight([path], "hea-605") == 0
    assert not fetched
    with pytest.raises(gate.Hold, match="already matches hea-100"):
        gate.preflight([path], "hea-100")

    pr["isDraft"] = False
    with pytest.raises(gate.Hold, match="shared-core work waits for PR #100"):
        gate.preflight([path], "hea-605")
    assert len(fetched) == 1


def _launch_dispatch(tmp_path, monkeypatch, note, check=False, hold=None):
    gate = _gate()
    monkeypatch.setattr(gate, "acquire_build", lambda paths, stack: None)

    def preflight(paths, item):
        if hold:
            raise gate.Hold(hold)
        return 0

    monkeypatch.setattr(gate, "preflight", preflight)
    _write_record(tmp_path, [NORMAL_FILE])
    calls = []
    monkeypatch.setattr(gate.subprocess, "run", lambda command, **kwargs: calls.append((command, kwargs.get("env", {}))))
    monkeypatch.setattr(gate, "read", lambda command, cwd=None: b"https://github.com/davidsods/hearth.git")
    args = type("Args", (), {
        "item": "hea-605", "paths": [NORMAL_FILE], "safety": "normal", "check": check,
        "checkout": tmp_path, "tool": "codex", "note": note,
    })()
    gate.dispatch(args)
    return calls


def test_dispatch_passes_optional_note_to_forge_work(tmp_path, monkeypatch):
    command, env = _launch_dispatch(tmp_path, monkeypatch, "Do not touch evals/baselines.")[-1]
    assert command[1:] == ["work", "hea-605", "--tool", "codex", "--note=Do not touch evals/baselines."]
    assert env["HEARTH_FORGE_DISPATCH"] == "1"
    assert env["FORGE_NO_RUNNER"] == "1"


def test_dispatch_passes_note_that_looks_like_a_flag_as_one_argument(tmp_path, monkeypatch):
    command, _ = _launch_dispatch(tmp_path, monkeypatch, "--tool claude")[-1]
    assert command[-1] == "--note=--tool claude"
    assert command.count("--tool") == 1


def test_dispatch_without_note_keeps_existing_command(tmp_path, monkeypatch):
    command, env = _launch_dispatch(tmp_path, monkeypatch, None)[-1]
    assert command[1:] == ["work", "hea-605", "--tool", "codex"]
    assert env["FORGE_NO_RUNNER"] == "1"


def test_dispatch_note_does_not_bypass_a_gate_hold(tmp_path, monkeypatch):
    with pytest.raises(Exception, match="shared-core slot"):
        _launch_dispatch(tmp_path, monkeypatch, "answer", hold="another Forge build holds the shared-core slot")


def test_dispatch_check_with_note_launches_nothing(tmp_path, monkeypatch):
    assert _launch_dispatch(tmp_path, monkeypatch, "answer", check=True) == []


def test_repo_forge_wrapper_passes_no_runner_to_real_forge(tmp_path):
    fake_root = tmp_path / "repo"
    (fake_root / "scripts").mkdir(parents=True)
    wrapper = fake_root / "scripts" / "forge"
    wrapper.write_text((ROOT / "scripts" / "forge").read_text())
    real = tmp_path / ".venv" / "bin" / "forge"
    real.parent.mkdir(parents=True)
    real.write_text("#!/bin/sh\necho no_runner=AAA\n".replace("AAA", "$" + "{FORGE_NO_RUNNER:-unset}"))
    real.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "FORGE_NO_RUNNER"}
    result = subprocess.run([sys.executable, str(wrapper), "next"], cwd=fake_root, env=env,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "no_runner=1" in result.stdout
    assert len(result.stderr.splitlines()) == 1
    assert "Forge warning:" in result.stderr
    assert ".venv/bin/python is missing" in result.stderr
    assert "without the docs/flags.md exclusion" in result.stderr


def test_repo_forge_wrapper_excludes_generated_flags_from_file_queue(tmp_path):
    fake_root = tmp_path / "repo"
    (fake_root / "scripts").mkdir(parents=True)
    wrapper = fake_root / "scripts" / "forge"
    shutil.copyfile(WRAPPER, wrapper)
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.symlink_to(sys.executable)
    package = tmp_path / "packages" / "forge"
    workflows = package / "workflows"
    workflows.mkdir(parents=True)
    (package / "__init__.py").touch()
    (workflows / "__init__.py").touch()
    (workflows / "file_queue.py").write_text(
        '_EXCLUDED_FILES = {".test_durations"}\n'
        'def shared_path(left, right, **kwargs):\n'
        '    return right if right == left or right.startswith(left + "/") else None\n'
    )
    (package / "cli.py").write_text(
        'import json, os, sys\n'
        'from forge.workflows import file_queue\n'
        'def main():\n'
        '    print(json.dumps({\n'
        '        "excluded": sorted(file_queue._EXCLUDED_FILES),\n'
        '        "flags_overlap": file_queue.shared_path("docs", "docs/flags.md"),\n'
        '        "real_overlap": file_queue.shared_path("src", "src/flags.py", b_actual=True),\n'
        '        "argv": sys.argv,\n'
        '        "no_runner": os.environ["FORGE_NO_RUNNER"],\n'
        '    }))\n'
        '    return 0\n'
    )
    env = {**os.environ, "PYTHONPATH": str(package.parent), "FORGE_NO_RUNNER": "0"}
    env.pop("HEARTH_FORGE_DISPATCH", None)
    command = [sys.executable, str(wrapper), "work", "hea-605", "--note=Keep args intact"]
    refused = subprocess.run(command, cwd=fake_root, env=env, capture_output=True, text=True, timeout=20)
    assert refused.returncode == 2
    assert "Refusing native" in refused.stderr

    env["HEARTH_FORGE_DISPATCH"] = "1"
    allowed = subprocess.run(command, cwd=fake_root, env=env, capture_output=True, text=True, timeout=20)
    assert allowed.returncode == 0, allowed.stderr
    assert allowed.stderr == ""
    assert json.loads(allowed.stdout) == {
        "excluded": [".test_durations", "docs/flags.md"],
        "flags_overlap": None,
        "real_overlap": "src/flags.py",
        "argv": command[1:],
        "no_runner": "1",
    }


@pytest.mark.parametrize("missing", [
    ("_EXCLUDED_FILES",), ("shared_path",), ("_EXCLUDED_FILES", "shared_path"),
])
def test_repo_forge_wrapper_warns_when_file_queue_attributes_are_missing(tmp_path, missing):
    fake_root = tmp_path / "repo"
    wrapper = fake_root / "scripts" / "forge"
    wrapper.parent.mkdir(parents=True)
    shutil.copyfile(WRAPPER, wrapper)
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.symlink_to(sys.executable)
    package = tmp_path / "packages" / "forge"
    workflows = package / "workflows"
    workflows.mkdir(parents=True)
    (package / "__init__.py").touch()
    (workflows / "__init__.py").touch()
    attributes = {
        "_EXCLUDED_FILES": "_EXCLUDED_FILES = set()\n",
        "shared_path": "def shared_path(a, b, **kwargs):\n    return None\n",
    }
    (workflows / "file_queue.py").write_text(
        "".join(source for name, source in attributes.items() if name not in missing)
    )
    (package / "cli.py").write_text('def main():\n    print("Forge CLI ran")\n    return 0\n')

    env = {**os.environ, "PYTHONPATH": str(package.parent)}
    result = subprocess.run([sys.executable, str(wrapper), "next"], cwd=fake_root, env=env,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Forge CLI ran\n"
    assert len(result.stderr.splitlines()) == 1
    assert f"Forge warning: file_queue is missing {', '.join(missing)}." in result.stderr
