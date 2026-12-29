"""Grok Build lane: pinned model, uncapped budget, prompt rules, ledger behavior (hermetic)."""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import tomllib
from contextlib import ExitStack
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LANE = ROOT / "scripts" / "grok-lane.py"
SHA = "a" * 40
CASE = "evals/features/hea123-case.yaml"


@pytest.fixture
def lane():
    spec = importlib.util.spec_from_file_location("grok_lane", LANE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_repo(root, files):
    env = {k: v for k, v in os.environ.items()
           if (not k.startswith("GIT_") or k in ("GIT_EXEC_PATH",)) and k != "GROK_BUILD_API_KEY"}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")

    def run(*cmd):
        return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                               *cmd], cwd=root, env=env, check=True, capture_output=True, text=True)
    run("init", "-q")
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    run("add", ".")
    run("commit", "-q", "-m", "base")
    return run("rev-parse", "HEAD").stdout.strip()


def _setup(lane, monkeypatch, tmp_path, files=None, **config):
    """Patch config, policy and network so submit() runs with no side effects."""
    base = {"enabled": True, "maximum_concurrent": 2, "uncapped": False,
            "weekly_tokens": 0, "reserve_tokens_per_run": 100000}
    base.update(config)
    monkeypatch.setattr(lane, "CONFIG", base)
    fake_root = tmp_path / "repo"
    fake_root.mkdir()
    sha = _make_repo(fake_root, {"scripts/x.py": "x\n", **(files or {})})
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
    monkeypatch.setitem(policy, "github", lambda *a: {"commit": {"sha": sha}})
    monkeypatch.setitem(policy, "acquire_build", lambda paths, stack: "slot-1")
    monkeypatch.setitem(policy, "paths_match", lambda paths, kind: False)
    args = argparse.Namespace(ticket="HEA-123", paths=["scripts/x.py", CASE], prompt=scope,
                          safety="normal", case_exempt=False)
    return args, sent


def _submit(lane, args, tmp_path, jobs):
    with ExitStack() as stack:
        lane.submit(args, "test-key", tmp_path, jobs, stack)


def test_exempt_payload_tells_agent_not_to_create_eval_case(lane):
    paths = ["scripts/x.py", CASE]
    text = lane.payload("HEA-123", "scope", paths, SHA, "bc-x", case_exempt=True)["prompt"]["text"]
    assert "exempt from the feature-ticket case gate; do not create an eval case file" in text
    assert "If the allowed paths listed above include a new eval case path" not in text
    assert "create the new hermetic (mock) eval case file" not in text
    assert "Write the case in the format" not in text


def test_submit_threads_case_exempt_into_payload(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths, args.case_exempt = ["scripts/x.py", CASE], True
    _submit(lane, args, tmp_path, [])
    text = sent[0][1]["prompt"]["text"]
    assert "do not create an eval case file" in text
    assert "If the allowed paths listed above include" not in text


def test_payload_pins_composer_without_fast(lane):
    body = lane.payload("HEA-123", "scope", ["a.py"], SHA, "bc-x")
    assert body["model"] == {"id": "composer-2.5", "params": [{"id": "fast", "value": "false"}]}


def test_prompt_has_eval_case_license_and_oss_first_rules(lane):
    text = lane.payload("HEA-123", "scope", ["a.py"], SHA, "bc-x")["prompt"]["text"]
    assert "non-safety" in text
    assert "new hermetic (mock) eval case file there" in text
    assert "evals/features/" in text and "evals/roundtrip/" in text and "hearth-nb/evals/" in text
    assert "directly under evals/" in text
    assert "ci-check-feature-ticket-case.py" in text
    assert "HEA-123" in text
    assert "Include HEA-123 in the PR title" in text
    assert "CI detects the ticket from the PR title" in text
    assert "If the allowed paths listed above include a new eval case path" in text
    assert ("If the allowed paths include no eval case path, this PR is exempt from the "
            "feature-ticket case gate; do not create an eval case file.") in text
    assert "unless the PR is exempt" not in text
    assert "Never create files outside the allowed paths" in text
    assert "approved scope includes" not in text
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


def test_submit_holds_without_case_path_or_exemption(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths = ["scripts/x.py"]
    jobs = []
    with pytest.raises(lane.Hold, match="new eval case path, or pass --case-exempt"):
        _submit(lane, args, tmp_path, jobs)
    assert not sent and not jobs


def test_submit_proceeds_with_case_exempt(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths, args.case_exempt = ["scripts/x.py"], True
    _submit(lane, args, tmp_path, [])
    assert len(sent) == 1


def test_submit_proceeds_with_new_case_path(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    _submit(lane, args, tmp_path, [])
    assert len(sent) == 1


def test_submit_holds_when_case_path_exists_at_main(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, files={CASE: "cases: []\n"}, uncapped=True)
    jobs = []
    with pytest.raises(lane.Hold, match="new eval case path"):
        _submit(lane, args, tmp_path, jobs)
    assert not sent and not jobs


def test_submit_holds_when_case_ancestor_is_a_file_at_main(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, files={"evals/features": "file\n"}, uncapped=True)
    with pytest.raises(lane.Hold, match="new eval case path"):
        _submit(lane, args, tmp_path, [])
    assert not sent


def test_submit_holds_when_main_commit_cannot_be_inspected(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    monkeypatch.setitem(lane.POLICY, "github", lambda *a: {"commit": {"sha": SHA}})
    real_git = lane.git
    fetches = []

    def stub_fetch(*cmd):
        if cmd and cmd[0] == "fetch":
            fetches.append(cmd)  # never contact a remote from the test
            return subprocess.CompletedProcess(cmd, 1, "", "")
        return real_git(*cmd)

    monkeypatch.setattr(lane, "git", stub_fetch)
    with pytest.raises(lane.Hold, match="cannot inspect the main commit"):
        _submit(lane, args, tmp_path, [])
    assert not sent
    assert fetches and "--no-write-fetch-head" in fetches[0]


@pytest.mark.parametrize("path,ok", [
    ("evals/features/a.yaml", True), ("evals/roundtrip/a.yml", True),
    ("hearth-nb/evals/a.yaml", True), ("evals/a.yaml", True),
    ("evals/baselines/a.yaml", False), ("evals/features/a.json", False),
    ("evals/sub/a.yaml", False), ("scripts/a.yaml", False)])
def test_case_path_matches_ci_rule(lane, path, ok):
    assert lane.is_allowed_case_path(path) is ok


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


def test_committed_toml_enables_lane_with_two_concurrent_and_valid_budget():
    config = tomllib.loads((ROOT / "grok-lane.toml").read_text())
    assert config["enabled"] is True
    assert config["maximum_concurrent"] == 2
    budget = config.get("weekly_tokens")
    # David left the weekly amount uncapped for now.
    assert config.get("uncapped") is True or (type(budget) is int and budget == -1)
    assert config["reserve_tokens_per_run"] > 0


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
