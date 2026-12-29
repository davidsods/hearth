"""Grok Build lane: pinned model, uncapped budget, prompt rules, ledger behavior (hermetic)."""

from __future__ import annotations

import argparse
import importlib.util
import tomllib
from contextlib import ExitStack
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LANE = ROOT / "scripts" / "grok-lane.py"
SHA = "a" * 40


@pytest.fixture
def lane():
    spec = importlib.util.spec_from_file_location("grok_lane", LANE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _setup(lane, monkeypatch, tmp_path, **config):
    """Patch config, policy and network so submit() runs with no side effects."""
    base = {"enabled": True, "maximum_concurrent": 2, "uncapped": False,
            "weekly_tokens": 0, "reserve_tokens_per_run": 100000}
    base.update(config)
    monkeypatch.setattr(lane, "CONFIG", base)
    fake_root = tmp_path / "repo"
    fake_root.mkdir()
    monkeypatch.setattr(lane, "ROOT", fake_root)
    scopes = tmp_path / "grok-scopes"
    scopes.mkdir()
    scope = scopes / "scope.md"
    scope.write_text("Synthetic scope.\n")
    sent = []

    def fake_api(path, key, payload=None):
        sent.append((path, payload))
        return {"agent": {"id": payload["agentId"]}, "run": {"id": "run-" + "1" * 36}}

    monkeypatch.setattr(lane, "api", fake_api)
    policy = lane.POLICY
    monkeypatch.setitem(policy, "check_paths", lambda paths: None)
    monkeypatch.setitem(policy, "route", lambda paths, safety: "agent")
    monkeypatch.setitem(policy, "preflight", lambda paths, ticket: None)
    monkeypatch.setitem(policy, "github", lambda *a: {"commit": {"sha": SHA}})
    monkeypatch.setitem(policy, "acquire_build", lambda paths, stack: "slot-1")
    monkeypatch.setitem(policy, "paths_match", lambda paths, kind: False)
    monkeypatch.setattr(lane, "ensure_commit", lambda sha: None)
    monkeypatch.setattr(lane, "exists_at", lambda sha, rel: False)
    monkeypatch.setattr(lane, "ancestor_is_file", lambda sha, rel: False)
    args = argparse.Namespace(ticket="HEA-123", paths=["scripts/x.py", "evals/features/hea123-case.yaml"], prompt=scope, safety="normal")
    return args, sent


def _submit(lane, args, tmp_path, jobs):
    with ExitStack() as stack:
        lane.submit(args, "test-key", tmp_path, jobs, stack)


def test_payload_pins_composer_without_fast(lane):
    body = lane.payload("HEA-123", "scope", ["a.py"], SHA, "bc-x")
    assert body["model"] == {"id": "composer-2.5", "params": [{"id": "fast", "value": "false"}]}


def test_prompt_has_eval_case_license_and_oss_first_rules(lane):
    text = lane.payload("HEA-123", "scope", ["a.py"], SHA, "bc-x")["prompt"]["text"]
    assert "non-safety" in text
    assert "NEW hermetic (mock) eval case" in text
    assert "evals/features/" in text and "evals/roundtrip/" in text and "hearth-nb/evals/" in text
    assert "directly under evals/" in text
    assert "ci-check-feature-ticket-case.py" in text
    assert "HEA-123" in text
    assert "must be one of the allowed paths listed above" in text
    assert "Never edit an existing eval dataset" in text
    assert "cases[].inputs" in text and "nb_mock_full_turn" in text
    assert '"message"-only case does not satisfy the gate' in text
    assert "MIT, Apache-2.0 or BSD" in text
    assert "GPL, LGPL, AGPL, MPL" in text
    assert "Prefer adding no dependencies" in text
    assert "open-source options" in text and "name the one chosen" in text
    assert "name the package and its version" in text and "beat the alternatives" in text


def test_uncapped_flag_skips_weekly_ceiling(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True, weekly_tokens=0)
    jobs = []
    _submit(lane, args, tmp_path, jobs)
    assert sent and sent[0][1]["model"]["params"] == [{"id": "fast", "value": "false"}]
    assert jobs[0]["status"] == "SUBMITTED"


def test_uncapped_without_weekly_tokens_key(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    del lane.CONFIG["weekly_tokens"]
    _submit(lane, args, tmp_path, [])
    assert len(sent) == 1


def test_capped_without_weekly_tokens_key_holds(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=False)
    del lane.CONFIG["weekly_tokens"]
    with pytest.raises(lane.Hold, match="weekly token budget"):
        _submit(lane, args, tmp_path, [])
    assert not sent


@pytest.mark.parametrize("paths", [
    ["scripts/x.py"],
    ["scripts/x.py", "evals/baselines/hea123.json"],
    ["evals/baselines/hea123.yaml"],
    ["evals/features/hea123.json"],
    ["evals/sub/dir/x.yaml"],
])
def test_submit_holds_without_case_path(lane, monkeypatch, tmp_path, paths):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths = paths
    with pytest.raises(lane.Hold, match="eval case path"):
        _submit(lane, args, tmp_path, [])
    assert not sent


@pytest.mark.parametrize("case", [
    "evals/features/hea123-case.yml", "evals/roundtrip/x.yaml",
    "hearth-nb/evals/x.yaml", "evals/hea123-x.yaml",
])
def test_submit_proceeds_with_case_path(lane, monkeypatch, tmp_path, case):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths = ["scripts/x.py", case]
    _submit(lane, args, tmp_path, [])
    assert len(sent) == 1


def test_submit_holds_when_only_case_path_exists_at_main(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    seen = []
    monkeypatch.setattr(lane, "exists_at", lambda sha, rel: seen.append((sha, rel)) or True)
    jobs = []
    with pytest.raises(lane.Hold, match="already exists"):
        _submit(lane, args, tmp_path, jobs)
    assert seen == [(SHA, "evals/features/hea123-case.yaml")]
    assert not sent and not jobs


def test_submit_proceeds_when_one_case_path_is_new(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths = ["scripts/x.py", "evals/features/old.yaml", "evals/features/new.yaml"]
    monkeypatch.setattr(lane, "exists_at", lambda sha, rel: rel.endswith("old.yaml"))
    _submit(lane, args, tmp_path, [])
    assert len(sent) == 1


def test_weekly_tokens_minus_one_means_uncapped(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=False, weekly_tokens=-1)
    _submit(lane, args, tmp_path, [])
    assert len(sent) == 1


@pytest.mark.parametrize("budget", [-1.0, 1e9, True, "-1", None])
def test_non_integer_weekly_tokens_is_not_uncapped(lane, monkeypatch, tmp_path, budget):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=False, weekly_tokens=budget)
    with pytest.raises(lane.Hold, match="weekly token budget"):
        _submit(lane, args, tmp_path, [])
    assert not sent


def test_capped_config_refuses_when_over_budget(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, weekly_tokens=0)
    with pytest.raises(lane.Hold, match="weekly token budget"):
        _submit(lane, args, tmp_path, [])
    assert not sent


def test_capped_config_refuses_when_used_plus_reserve_exceeds(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, weekly_tokens=150000)
    jobs = [{"ticket": "HEA-1", "active": False, "week": lane.week(), "reserve": 100000, "tokens": 100000}]
    with pytest.raises(lane.Hold, match="weekly token budget"):
        _submit(lane, args, tmp_path, jobs)
    assert not sent


def test_capped_config_allows_within_budget(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, weekly_tokens=200000)
    _submit(lane, args, tmp_path, [])
    assert len(sent) == 1


@pytest.mark.parametrize("reserve", [0, -5, "100", 1.5, True])
def test_uncapped_still_validates_reserve(lane, monkeypatch, tmp_path, reserve):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True, reserve_tokens_per_run=reserve)
    with pytest.raises(lane.Hold, match="positive integer"):
        _submit(lane, args, tmp_path, [])
    assert not sent


@pytest.mark.parametrize("cap", [0, 4, "2", None])
def test_uncapped_still_validates_concurrency_range(lane, monkeypatch, tmp_path, cap):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True, maximum_concurrent=cap)
    with pytest.raises(lane.Hold, match="between 1 and 3"):
        _submit(lane, args, tmp_path, [])
    assert not sent


def test_concurrency_cap_enforced_even_when_uncapped(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    jobs = [{"ticket": f"HEA-{n}", "active": True, "week": lane.week(), "reserve": 1} for n in (7, 8)]
    with pytest.raises(lane.Hold, match="concurrency cap"):
        _submit(lane, args, tmp_path, jobs)
    assert not sent


def test_poll_records_usage_tokens(lane, monkeypatch):
    agent, run = "bc-" + "0" * 36, "run-" + "2" * 36

    def fake_api(path, key, payload=None):
        if path.endswith("/usage?runId=" + run):
            return {"totalUsage": {"totalTokens": 4321}}
        return {"status": "FINISHED", "git": {"branches": [
            {"prUrl": lane.REPO + "/pull/99"}]}}

    monkeypatch.setattr(lane, "api", fake_api)
    job = {"ticket": "HEA-123", "agent": agent, "run": run, "active": True, "reserve": 100000}
    lane.poll(job, "test-key")
    assert job["tokens"] == 4321
    assert job["active"] is False and job["status"] == "FINISHED" and job["pr"] == 99


def test_committed_toml_enables_lane_with_two_concurrent_and_uncapped():
    config = tomllib.loads((ROOT / "grok-lane.toml").read_text())
    assert config["enabled"] is True
    assert config["maximum_concurrent"] == 2
    assert config["uncapped"] is True
    assert config["reserve_tokens_per_run"] > 0


def _git_repo(tmp_path):
    import subprocess
    repo = tmp_path / "gitrepo"
    (repo / "evals").mkdir(parents=True)
    (repo / "evals" / "old.yaml").write_text("x: 1\n")

    def run(*a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                              cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    run("init", "-q")
    run("add", ".")
    run("commit", "-q", "-m", "init")
    return repo, run("rev-parse", "HEAD")


def test_exists_at_path_present(lane, monkeypatch, tmp_path):
    repo, sha = _git_repo(tmp_path)
    monkeypatch.setattr(lane, "ROOT", repo)
    assert lane.exists_at(sha, "evals/old.yaml") is True


def test_exists_at_path_absent_is_new(lane, monkeypatch, tmp_path):
    repo, sha = _git_repo(tmp_path)
    monkeypatch.setattr(lane, "ROOT", repo)
    assert lane.exists_at(sha, "evals/new.yaml") is False


def test_exists_at_missing_commit_holds(lane, monkeypatch, tmp_path):
    repo, _ = _git_repo(tmp_path)
    monkeypatch.setattr(lane, "ROOT", repo)
    with pytest.raises(lane.Hold, match="cannot inspect main locally"):
        lane.exists_at("b" * 40, "evals/new.yaml")


def test_git_does_not_receive_grok_key(lane, monkeypatch, tmp_path):
    repo, sha = _git_repo(tmp_path)
    monkeypatch.setattr(lane, "ROOT", repo)
    monkeypatch.setenv("GROK_BUILD_API_KEY", "secret-value")
    monkeypatch.setenv("HEARTH_TEST_KEEP", "kept")
    envs = []
    real = lane.subprocess.run

    def spy(cmd, **kw):
        envs.append(kw.get("env"))
        return real(cmd, **kw)
    monkeypatch.setattr(lane.subprocess, "run", spy)
    lane.exists_at(sha, "evals/old.yaml")
    assert envs and all(e is not None and "GROK_BUILD_API_KEY" not in e for e in envs)
    assert all(e.get("HEARTH_TEST_KEEP") == "kept" and "PATH" in e for e in envs)


def test_main_removes_key_from_environment(lane, monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_BUILD_API_KEY", "secret-value")
    monkeypatch.setattr(lane, "CONFIG", {"enabled": True, "maximum_concurrent": 2})
    monkeypatch.setattr("sys.argv", ["grok-lane.py", "status"])
    seen = {}

    def stop():
        seen["env"] = dict(lane.os.environ)
        raise lane.Hold("stop here")
    monkeypatch.setitem(lane.POLICY, "policy_directory", stop)
    assert lane.main() == 1
    assert "GROK_BUILD_API_KEY" not in seen["env"]
    assert "GROK_BUILD_API_KEY" not in lane.os.environ


def _tree_repo(tmp_path):
    repo, sha = _git_repo(tmp_path)
    return repo, sha


def test_ancestor_file_detected(lane, monkeypatch, tmp_path):
    repo, sha = _tree_repo(tmp_path)
    monkeypatch.setattr(lane, "ROOT", repo)
    # evals/old.yaml is a tracked file, so nothing can be created beneath it
    assert lane.ancestor_is_file(sha, "evals/old.yaml/new.yaml") is True
    assert lane.ancestor_is_file(sha, "evals/new.yaml") is False
    assert lane.ancestor_is_file(sha, "evals/deeper/new.yaml") is False


def test_ancestor_missing_commit_holds(lane, monkeypatch, tmp_path):
    repo, _ = _tree_repo(tmp_path)
    monkeypatch.setattr(lane, "ROOT", repo)
    with pytest.raises(lane.Hold, match="cannot inspect main locally"):
        lane.ancestor_is_file("b" * 40, "evals/new.yaml")


def test_submit_holds_when_case_path_ancestor_is_file(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths = ["scripts/x.py", "evals/features/some-existing-file.yaml/new.yaml"]
    monkeypatch.setattr(lane, "ancestor_is_file", lambda sha, rel: "existing-file" in rel)
    jobs = []
    with pytest.raises(lane.Hold, match="ancestor"):
        _submit(lane, args, tmp_path, jobs)
    assert not sent and not jobs


def test_submit_fetches_missing_main_commit_before_case_checks(lane, monkeypatch, tmp_path):
    import subprocess
    origin = tmp_path / "origin"
    origin.mkdir()

    def run(cwd, *a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                              cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
    run(origin, "init", "-q")
    (origin / "evals").mkdir()
    (origin / "evals" / "old.yaml").write_text("x: 1\n")
    run(origin, "add", ".")
    run(origin, "commit", "-q", "-m", "one")
    run(tmp_path, "clone", "-q", str(origin), str(tmp_path / "clone"))
    (origin / "evals" / "other.yaml").write_text("y: 1\n")
    run(origin, "add", ".")
    run(origin, "commit", "-q", "-m", "two")
    main_sha = run(origin, "rev-parse", "HEAD")

    real_ensure, real_exists, real_ancestor = lane.ensure_commit, lane.exists_at, lane.ancestor_is_file
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    clone = tmp_path / "clone"
    monkeypatch.setattr(lane, "ROOT", clone)
    monkeypatch.setitem(lane.POLICY, "github", lambda *a: {"commit": {"sha": main_sha}})
    monkeypatch.setattr(lane, "ensure_commit", real_ensure)
    monkeypatch.setattr(lane, "exists_at", real_exists)
    monkeypatch.setattr(lane, "ancestor_is_file", real_ancestor)
    assert subprocess.run(["git", "cat-file", "-e", f"{main_sha}^{{commit}}"], cwd=clone).returncode != 0
    _submit(lane, args, tmp_path, [])
    assert sent
    assert subprocess.run(["git", "cat-file", "-e", f"{main_sha}^{{commit}}"], cwd=clone).returncode == 0
