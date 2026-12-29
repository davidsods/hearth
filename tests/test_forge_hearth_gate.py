"""Forge gate: native work refusal, browser safety paths, advisory-only merges."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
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
        assert gate.route([name], "normal") == "architecture", name


def test_safety_path_merge_still_waits_for_architecture():
    gate = _gate()
    args = type("Args", (), {"safety": "normal", "pr": 1, "item": "hea-605", "execute": False})()
    try:
        gate.merge(args, ["hearth-nb/src/hearth_nb/browser/runtime.py"], "0" * 40)
    except gate.Hold as error:
        assert "Architecture owns this merge" in str(error)
    else:
        raise AssertionError("safety-path merge was not held for Architecture")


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


def test_settings_py_routes_to_architecture():
    gate = _gate()
    assert gate.route(["hearth-nb/src/hearth_nb/settings.py"], "normal") == "architecture"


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


def test_dispatch_safety_path_allowed_with_architecture_opt_in(tmp_path, monkeypatch, capsys):
    gate = _gate()
    reached = _stub_dispatch_gates(gate, monkeypatch)
    gate.dispatch(_dispatch_args(tmp_path, [SAFETY_FILE], "architecture"))
    assert reached == ["acquire", "preflight"]
    assert "Architecture reviews and merges" in capsys.readouterr().out


def test_dispatch_safety_path_refused_with_normal(tmp_path, monkeypatch):
    gate = _gate()
    reached = _stub_dispatch_gates(gate, monkeypatch)
    try:
        gate.dispatch(_dispatch_args(tmp_path, [SAFETY_FILE], "normal"))
    except gate.Hold as error:
        assert "the pilot accepts only non-safety work" in str(error)
    else:
        raise AssertionError("safety path dispatched without the opt-in")
    assert reached == []


def test_dispatch_non_safety_normal_still_works(tmp_path, monkeypatch, capsys):
    gate = _gate()
    reached = _stub_dispatch_gates(gate, monkeypatch)
    gate.dispatch(_dispatch_args(tmp_path, [NORMAL_FILE], "normal"))
    assert reached == ["acquire", "preflight"]
    assert "Architecture reviews" not in capsys.readouterr().out


def test_dispatch_recorded_scope_safety_path_needs_opt_in(tmp_path, monkeypatch):
    gate = _gate()
    reached = _stub_dispatch_gates(gate, monkeypatch)
    _write_record(tmp_path, [SAFETY_FILE])
    # Isolate the recorded-scope gate: let the --paths gate see a non-safety list.
    real_route = gate.route
    first = []

    def route_once_agent(paths, safety):
        if not first:
            first.append(1)
            return "agent"
        return real_route(paths, safety)

    monkeypatch.setattr(gate, "route", route_once_agent)
    try:
        gate.dispatch(_dispatch_args(tmp_path, [SAFETY_FILE], "normal"))
    except gate.Hold as error:
        assert "recorded scope touches a safety path" in str(error)
    else:
        raise AssertionError("recorded safety scope accepted with --safety normal")
    assert reached == []

    monkeypatch.setattr(gate, "route", real_route)
    gate.dispatch(_dispatch_args(tmp_path, [SAFETY_FILE], "architecture"))
    assert reached == ["acquire", "preflight"]


def test_merge_still_refuses_safety_path_even_with_architecture_flag():
    gate = _gate()
    args = type("Args", (), {"safety": "architecture", "pr": 1, "item": "hea-605", "execute": True})()
    try:
        gate.merge(args, [SAFETY_FILE], "0" * 40)
    except gate.Hold as error:
        assert "Architecture owns this merge" in str(error)
    else:
        raise AssertionError("safety-path merge was allowed")


def test_review_execute_still_refuses_safety_path_merge(tmp_path, monkeypatch):
    gate = _gate()
    monkeypatch.setattr(gate, "policy_directory", lambda: tmp_path)
    head = "a" * 40
    monkeypatch.setattr(gate, "guard_diff", lambda args: ([SAFETY_FILE], 1))
    calls = []

    def fake_read(command, cwd=None):
        calls.append(command)
        return head.encode() if command[:2] == ["git", "rev-parse"] else b""

    def fake_github(*a):
        raise AssertionError(a)

    monkeypatch.setattr(gate, "read", fake_read)
    monkeypatch.setattr(gate, "github", fake_github)
    for safety in ("normal", "architecture"):
        ledger = tmp_path / "review-rounds-hea-605.json"
        if ledger.exists():
            ledger.unlink()
        args = type("Args", (), {
            "round": 1, "item": "hea-605", "review_head": head, "result": "CLEAN",
            "head": "HEAD", "checkout": tmp_path, "safety": safety, "pr": 836,
            "execute": True, "paths": [SAFETY_FILE], "base": "origin/main",
        })()
        try:
            gate.review(args)
        except gate.Hold as error:
            assert "Architecture owns this merge" in str(error)
        else:
            raise AssertionError("review --execute merged a safety path")
        assert not any(command[:3] == ["gh", "pr", "merge"] for command in calls)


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


def _hold_message(gate, fn, *a, **k):
    try:
        fn(*a, **k)
    except gate.Hold as error:
        return str(error)
    raise AssertionError("expected Hold")


def _dispatch_launch_args(tmp_path, safety, check=False, paths=None):
    args = _dispatch_args(tmp_path, paths or [SAFETY_FILE], safety)
    args.check = check
    return args


def _stub_launch(gate, monkeypatch, tmp_path):
    policy = tmp_path / "policy"
    policy.mkdir()
    monkeypatch.setattr(gate, "policy_directory", lambda: policy)
    monkeypatch.setattr(gate, "acquire_build", lambda paths, stack: 0)
    monkeypatch.setattr(gate, "preflight", lambda paths, item: 0)
    origin = tmp_path / "origin"
    origin.mkdir()
    monkeypatch.setattr(gate, "read", lambda command, cwd=None: str(origin).encode())
    _write_record(tmp_path, [SAFETY_FILE])
    launched = []

    def fake_run(command, **k):
        launched.append((command, (policy / "safety-architecture-hea-605").exists()))

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    return policy, launched


def test_dispatch_architecture_writes_marker_before_launch(tmp_path, monkeypatch):
    gate = _gate()
    policy, launched = _stub_launch(gate, monkeypatch, tmp_path)
    gate.dispatch(_dispatch_launch_args(tmp_path, "architecture"))
    assert len(launched) == 1 and launched[0][1] is True
    assert (policy / "safety-architecture-hea-605").exists()


def test_dispatch_check_architecture_writes_no_marker(tmp_path, monkeypatch):
    gate = _gate()
    policy, launched = _stub_launch(gate, monkeypatch, tmp_path)
    gate.dispatch(_dispatch_launch_args(tmp_path, "architecture", check=True))
    assert launched == []
    assert list(policy.iterdir()) == []


def test_dispatch_normal_does_not_clear_marker(tmp_path, monkeypatch):
    gate = _gate()
    policy, launched = _stub_launch(gate, monkeypatch, tmp_path)
    gate.dispatch(_dispatch_launch_args(tmp_path, "architecture"))
    # The recorded scope is a safety path, so a later --safety normal dispatch is refused;
    # either way the marker must survive.
    try:
        gate.dispatch(_dispatch_launch_args(tmp_path, "normal", paths=[SAFETY_FILE]))
    except gate.Hold:
        pass
    record = tmp_path / ".factory" / "fixes" / "hea-605.json"
    record.write_text('{"scope": ["' + NORMAL_FILE + '"]}')
    gate.dispatch(_dispatch_launch_args(tmp_path, "normal", paths=[NORMAL_FILE]))
    assert len(launched) == 2
    assert (policy / "safety-architecture-hea-605").exists()


def test_merge_holds_when_marker_exists_even_with_normal_safety(tmp_path, monkeypatch):
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path)
    (tmp_path / "safety-architecture-hea-605").write_text("x")
    args = type("Args", (), {"safety": "normal", "pr": 1, "item": "HEA-605", "execute": True})()
    assert "Architecture owns this merge" in _hold_message(gate, gate.merge, args, [NORMAL_FILE], "a" * 40)
    assert calls == []


def test_merge_grok_style_call_holds_on_marker(tmp_path, monkeypatch):
    import argparse
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path, branch="cursor/x")
    (tmp_path / "safety-architecture-hea-605").write_text("x")
    args = argparse.Namespace(pr=1, safety="normal", checkout=tmp_path, execute=True, item="hea-605")
    msg = _hold_message(gate, gate.merge, args, [NORMAL_FILE], "a" * 40, branch="cursor/x")
    assert "Architecture owns this merge" in msg
    assert calls == []


def test_merge_grok_style_call_without_marker_proceeds(tmp_path, monkeypatch):
    import argparse
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path, branch="cursor/x")
    args = argparse.Namespace(pr=1, safety="normal", checkout=tmp_path, execute=True, item="hea-605")
    gate.merge(args, [NORMAL_FILE], "a" * 40, branch="cursor/x")
    assert any(c[:3] == ["gh", "pr", "merge"] for c in calls)


def test_merge_holds_when_item_missing(tmp_path, monkeypatch):
    import argparse
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path, branch="cursor/x")
    args = argparse.Namespace(pr=1, safety="normal", checkout=tmp_path, execute=True)
    assert "Architecture owns this merge" in _hold_message(
        gate, gate.merge, args, [NORMAL_FILE], "a" * 40, branch="cursor/x")
    bad = argparse.Namespace(pr=1, safety="normal", checkout=tmp_path, execute=True, item="nope")
    assert "Architecture owns this merge" in _hold_message(
        gate, gate.merge, bad, [NORMAL_FILE], "a" * 40, branch="cursor/x")
    assert calls == []


def test_merge_without_item_holds_even_when_branch_names_ticket(tmp_path, monkeypatch):
    import argparse
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path, branch="fix/hea-605")
    args = argparse.Namespace(pr=1, safety="normal", checkout=tmp_path, execute=True)
    assert "item slug is unknown" in _hold_message(
        gate, gate.merge, args, [NORMAL_FILE], "a" * 40, branch="fix/hea-605")
    assert calls == []


def test_merge_holds_when_branch_names_a_marked_different_ticket(tmp_path, monkeypatch):
    import argparse
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path, branch="cursor/hea-605-fix")
    (tmp_path / "safety-architecture-hea-605").write_text("x")
    args = argparse.Namespace(pr=1, safety="normal", checkout=tmp_path, execute=True, item="hea-627")
    assert "Architecture owns this merge" in _hold_message(
        gate, gate.merge, args, [NORMAL_FILE], "a" * 40, branch="cursor/hea-605-fix")
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in calls)


def test_merge_holds_when_pr_branch_names_a_marked_different_ticket(tmp_path, monkeypatch):
    import argparse
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path, branch="cursor/hea-605-fix")
    (tmp_path / "safety-architecture-hea-605").write_text("x")
    args = argparse.Namespace(pr=1, safety="normal", checkout=tmp_path, execute=True, item="hea-627")
    # Without an explicit branch the PR must be fix/hea-627, so this PR is refused as not owned.
    _hold_message(gate, gate.merge, args, [NORMAL_FILE], "a" * 40)
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in calls)


def test_merge_holds_when_declared_paths_include_safety_but_diff_is_normal(tmp_path, monkeypatch):
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path)
    args = type("Args", (), {"safety": "normal", "pr": 1, "item": "hea-605", "execute": True,
                             "paths": [SAFETY_FILE, NORMAL_FILE]})()
    assert "Architecture owns this merge" in _hold_message(gate, gate.merge, args, [NORMAL_FILE], "a" * 40)
    assert calls == []


def test_review_holds_when_declared_paths_include_safety_but_diff_is_normal(tmp_path, monkeypatch):
    gate = _gate()
    head = "a" * 40
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path)
    monkeypatch.setattr(gate, "guard_diff", lambda args: ({NORMAL_FILE: 1}, 1))
    monkeypatch.setattr(gate, "read", lambda command, cwd=None: calls.append(command) or (
        head.encode() if command[:2] == ["git", "rev-parse"] else b""))
    args = type("Args", (), {
        "round": 1, "item": "hea-605", "review_head": head, "result": "CLEAN", "head": "HEAD",
        "checkout": tmp_path, "safety": "normal", "pr": 836, "execute": True,
        "paths": [SAFETY_FILE, NORMAL_FILE], "base": "origin/main"})()
    assert "Architecture owns this merge" in _hold_message(gate, gate.review, args)
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in calls)


def test_merge_without_paths_attribute_and_non_safety_diff_proceeds(tmp_path, monkeypatch):
    gate = _gate()
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path)
    args = type("Args", (), {"safety": "normal", "pr": 1, "item": "hea-605", "execute": True})()
    gate.merge(args, [NORMAL_FILE], "a" * 40)
    assert any(c[:3] == ["gh", "pr", "merge"] for c in calls)


def test_review_without_pr_holds_when_declared_paths_include_safety(tmp_path, monkeypatch):
    gate = _gate()
    head = "a" * 40
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path)
    monkeypatch.setattr(gate, "guard_diff", lambda args: ({NORMAL_FILE: 1}, 1))
    monkeypatch.setattr(gate, "read", lambda command, cwd=None: calls.append(command) or (
        head.encode() if command[:2] == ["git", "rev-parse"] else b""))
    args = type("Args", (), {
        "round": 1, "item": "hea-605", "review_head": head, "result": "CLEAN", "head": "HEAD",
        "checkout": tmp_path, "safety": "normal", "pr": None, "execute": False,
        "paths": [SAFETY_FILE, NORMAL_FILE], "base": "origin/main"})()
    assert "declared --paths include a safety path" in _hold_message(gate, gate.review, args)


def test_review_holds_when_marker_exists_and_diff_is_normal(tmp_path, monkeypatch):
    gate = _gate()
    head = "a" * 40
    calls = _ok_merge_stubs(gate, monkeypatch, tmp_path)
    (tmp_path / "safety-architecture-hea-605").write_text("x")
    monkeypatch.setattr(gate, "guard_diff", lambda args: ({NORMAL_FILE: 1}, 1))
    monkeypatch.setattr(gate, "read", lambda command, cwd=None: calls.append(command) or (
        head.encode() if command[:2] == ["git", "rev-parse"] else b""))
    args = type("Args", (), {
        "round": 1, "item": "hea-605", "review_head": head, "result": "CLEAN", "head": "HEAD",
        "checkout": tmp_path, "safety": "normal", "pr": 836, "execute": True,
        "paths": [NORMAL_FILE], "base": "origin/main"})()
    assert "dispatched with --safety architecture" in _hold_message(gate, gate.review, args)
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in calls)



def _launch_dispatch(tmp_path, monkeypatch, note, check=False, hold=None):
    gate = _gate()
    monkeypatch.setattr(gate, "acquire_build", lambda paths, stack: None)

    def preflight(paths, item):
        if hold:
            raise gate.Hold(hold)
        return 0

    monkeypatch.setattr(gate, "preflight", preflight)
    monkeypatch.setattr(gate, "safety_marker", lambda item: tmp_path / "marker")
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
    import pytest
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
