"""Grok Build lane: model routing, budget, prompt rules, and ledger behavior (hermetic)."""

from __future__ import annotations

import argparse
import importlib.util
import json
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


def _setup(lane, monkeypatch, tmp_path, **config):
    """Patch config, policy and network so submit() runs with no side effects."""
    base = {"enabled": True, "maximum_concurrent": 2, "uncapped": False,
            "weekly_tokens": 0, "reserve_tokens_per_run": 100000}
    base.update(config)
    monkeypatch.setattr(lane, "CONFIG", base)
    # submit() only accepts scope files under ROOT.parent / "grok-scopes".
    monkeypatch.setattr(lane, "ROOT", tmp_path / "repo")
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
    monkeypatch.setitem(policy, "check_new_evals", lambda checkout, paths: None)
    monkeypatch.setitem(policy, "preflight", lambda paths, ticket: None)
    monkeypatch.setitem(policy, "github", lambda *a: {"commit": {"sha": SHA}})
    monkeypatch.setitem(policy, "acquire_build", lambda paths, stack: "slot-1")
    monkeypatch.setitem(policy, "paths_match", lambda paths, kind: False)
    args = argparse.Namespace(ticket="HEA-123", paths=["scripts/x.py", CASE], prompt=scope,
                          safety="normal", model="composer-2.5", fast="false")
    return args, sent


def _submit(lane, args, tmp_path, jobs):
    with ExitStack() as stack:
        lane.submit(args, "test-key", tmp_path, jobs, stack)


def _run_cli(lane, monkeypatch, tmp_path, argv):
    with monkeypatch.context() as cli:
        cli.setattr(lane.os, "environ", {"GROK_BUILD_API_KEY": "test-key"})
        cli.setattr("sys.argv", ["grok-lane.py", *argv])
        cli.setitem(lane.POLICY, "policy_directory", lambda: tmp_path)
        assert lane.main() == 0


@pytest.mark.parametrize("options,model,fast", [
    ([], "composer-2.5", "false"),
    (["--model", "custom-build", "--fast", "true"], "custom-build", "true"),
])
def test_submit_cli_records_routing(lane, monkeypatch, tmp_path, capsys, options, model, fast):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    _run_cli(lane, monkeypatch, tmp_path, [
        "submit", args.ticket, "--paths", *args.paths, "--prompt", str(args.prompt),
        "--safety", args.safety, *options,
    ])
    assert sent[0][1]["model"] == {"id": model, "params": [{"id": "fast", "value": fast}]}
    job, = json.loads((tmp_path / "grok-runs.json").read_text())
    assert job["model"] == model
    assert job["fast"] is (fast == "true")
    assert capsys.readouterr().out == f"{args.ticket}: submitted as {job['agent']} model={model} fast={fast}\n"


def test_prompt_has_eval_case_license_and_oss_first_rules(lane):
    text = lane.payload("HEA-123", "scope", ["a.py"], SHA, "bc-x")["prompt"]["text"]
    assert "non-safety" in text
    assert "NEW hermetic (mock) eval case for HEA-123" in text
    assert "evals/features/" in text and "evals/roundtrip/" in text and "hearth-nb/evals/" in text
    assert "never evals/baselines/" in text
    assert "ci-check-feature-ticket-case.py" in text
    assert "Include HEA-123 in the PR title" in text
    assert "Never edit an existing eval dataset" in text
    assert "only at a new eval case path that is itself one of the allowed paths" in text
    assert "Use the listed paths for product changes" in text
    assert "you may add or update synthetic tests" in text
    assert "update existing shared test fixtures" in text
    assert "Enable new non-safety features by default after their eval passes" in text
    assert "if none is listed" not in text
    assert "cases[].inputs" in text and "nb_mock_full_turn" in text
    assert "direct dependency must be MIT, Apache-2.0 or BSD" in text
    for lic in ("PSF/Python-2.0", "HPND/MIT-CMU", "ISC", "Zlib", "0BSD", "Unlicense"):
        assert lic in text
    assert "GPL, LGPL, AGPL, MPL" in text
    assert "Prefer adding no dependencies" in text
    assert "open-source options" in text and "name the one chosen" in text
    assert "name the package and its version" in text and "beat the alternatives" in text


def test_submit_without_case_path_is_not_gated(lane, monkeypatch, tmp_path):
    """The eval-case requirement lives in the prompt only; submit has no case-path gate."""
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths = ["scripts/x.py"]
    _submit(lane, args, tmp_path, [])
    assert len(sent) == 1
    assert "NEW hermetic (mock) eval case" in sent[0][1]["prompt"]["text"]


@pytest.mark.parametrize("paths", [
    ["one.py", "two.py", "three.py", CASE],
    ["HearthApp/project.yml"], ["tools/example.swift"], ["docs/browser.md"],
    ["tools/mail_read.py"], ["tools/calendar_read.py"], ["tools/contacts.py"], ["docs/messaging.md"],
])
def test_submit_refuses_large_or_excluded_scopes(lane, monkeypatch, tmp_path, paths):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths = paths
    with pytest.raises(lane.Hold, match="Grok Build only accepts"):
        _submit(lane, args, tmp_path, [])
    assert not sent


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


def test_committed_toml_enables_lane_with_three_concurrent_and_valid_budget():
    config = tomllib.loads((ROOT / "grok-lane.toml").read_text())
    assert config["enabled"] is True
    assert config["maximum_concurrent"] == 3
    budget = config.get("weekly_tokens")
    # David left the weekly amount uncapped for now.
    assert config.get("uncapped") is True or (type(budget) is int and budget == -1)
    assert config["reserve_tokens_per_run"] > 0


def test_main_removes_key_from_environment(lane, monkeypatch, tmp_path):
    monkeypatch.setattr(lane.os, "environ", {"GROK_BUILD_API_KEY": "test-key"})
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


def test_submit_stores_done_when_from_spec(lane, monkeypatch, tmp_path):
    args, _ = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    specs = tmp_path / "continuous" / "specs"
    specs.mkdir(parents=True)
    (specs / "HEA-123.json").write_text('{"done_when": "Component only. Routing remains follow-up work."}')
    jobs = []
    _submit(lane, args, tmp_path, jobs)
    assert jobs[0]["done_when"] == "Component only. Routing remains follow-up work."
    assert jobs[0]["paths"] == ["scripts/x.py", CASE]


def test_review_scope_uses_stored_done_when_and_paths(lane):
    text = lane.review_scope_text({"ticket": "HEA-548", "paths": ["a.py", "b.yaml"],
                                   "fix_test_paths": ["tests/test_app.py"],
                                   "done_when": "Routing remains follow-up work."})
    assert "Approved paths: a.py, b.yaml, tests/test_app.py." in text
    assert "Approved done_when: Routing remains follow-up work." in text
    assert "Judge findings against this approved scope" in text
    assert "Scope violations, bugs in required behavior" in text
    assert "regressions make the verdict FINDINGS" in text
    assert "Flag test edits that merely weaken coverage as blocking" in text


def test_existing_job_picks_up_done_when_from_spec(lane, monkeypatch, tmp_path):
    monkeypatch.setattr(lane, "ROOT", tmp_path / "repo")
    specs = tmp_path / "continuous" / "specs"
    specs.mkdir(parents=True)
    (specs / "HEA-548.json").write_text('{"done_when": "Natural-language routing remains follow-up work."}')
    text = lane.review_scope_text({"ticket": "HEA-548", "paths": ["evals/features/x.yaml"]})
    assert "Approved done_when: Natural-language routing remains follow-up work." in text
    assert "Approved paths: evals/features/x.yaml." in text


def test_missing_spec_does_not_use_scope_text(lane, monkeypatch, tmp_path):
    monkeypatch.setattr(lane, "ROOT", tmp_path / "repo")
    assert lane.approved_done_when("HEA-404", "Done when: Something else.\n") == ""


@pytest.mark.parametrize("paths,safety", [
    (["hearth-nb/src/hearth_nb/browser/runtime.py"], "normal"),
    (["scripts/x.py"], "architecture"),
])
def test_grok_submit_refuses_safety(lane, monkeypatch, tmp_path, paths, safety):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    args.paths = paths
    args.safety = safety
    with pytest.raises(lane.Hold, match="non-safety"):
        _submit(lane, args, tmp_path, [])
    assert not sent


def test_grok_submit_refuses_shared_core(lane, monkeypatch, tmp_path):
    args, sent = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    monkeypatch.setitem(lane.POLICY, "paths_match", lambda paths, kind: kind == "shared_core")
    with pytest.raises(lane.Hold, match="shared-core"):
        _submit(lane, args, tmp_path, [])
    assert not sent


@pytest.mark.parametrize("options,model,effort", [
    ([], "gpt-6.2-sol", "medium"),
    (["--model", "custom-review", "--effort", "xhigh"], "custom-review", "xhigh"),
])
def test_review_refreshes_legacy_clean_with_checklist(lane, monkeypatch, tmp_path, capsys, options, model, effort):
    monkeypatch.setattr(lane, "ROOT", tmp_path)
    policy = lane.POLICY
    monkeypatch.setitem(policy, "read", lambda command, *args: b"" if command[1] != "merge-base" else SHA.encode())
    monkeypatch.setitem(policy, "github", lambda *args: {
        "baseRefName": "main", "headRefName": "cursor/x", "headRefOid": SHA,
        "isCrossRepository": False, "isDraft": False, "state": "OPEN", "files": [{"path": CASE}],
    })
    monkeypatch.setitem(policy, "guard_diff", lambda args: ({CASE: 1}, 1))
    merges = []
    monkeypatch.setitem(policy, "merge", lambda *args, **kwargs: merges.append(args[2]))

    def codex_review(command, **kwargs):
        assert command[command.index("-m") + 1] == model
        assert command[command.index("-c") + 1] == f'model_reasoning_effort="{effort}"'
        prompt = command[-1]
        for term in ("blocking finding", "approval/no-send gates", "cannot be bypassed or replayed",
                     "fail closed on unreadable state", "personal data stays local", "Frozen paths and secrets",
                     ".factory/fixes", "obtain Architecture review"):
            assert term in prompt
        Path(command[command.index("-o") + 1]).write_text("VERDICT: CLEAN\n")

    monkeypatch.setattr(lane.subprocess, "run", codex_review)
    reviews = [{"head": str(n) * 40, "round": n, "result": "ISSUES"} for n in range(1, 4)]
    reviews.append({"head": SHA, "round": 4, "result": "CLEAN"})
    job = {"ticket": "HEA-123", "pr": 10, "status": "FINISHED", "paths": [CASE],
           "done_when": "Fixture passes. Obtain Architecture review.", "reviews": reviews}
    args = argparse.Namespace(pr=10, checkout=tmp_path, merge=True)
    with ExitStack() as stack, pytest.raises(lane.Hold, match="with the safety checklist"):
        lane.review_grok(args, [job], tmp_path, stack)
    assert merges == []
    lane.save(tmp_path, [job])
    _run_cli(lane, monkeypatch, tmp_path, ["review", "10", "--checkout", str(tmp_path), *options])
    job, = json.loads((tmp_path / "grok-runs.json").read_text())
    assert len(job["reviews"]) == 4
    assert job["reviews"][-1] == {"head": SHA, "round": 4, "result": "CLEAN",
                                 "safety_checklist": lane.SAFETY_CHECKLIST_VERSION,
                                 "model": model, "effort": effort}
    assert capsys.readouterr().out == f"PR #10 round 4: CLEAN model={model} effort={effort}\n"
    with ExitStack() as stack:
        lane.review_grok(args, [job], tmp_path, stack)
    assert merges == [SHA]


def test_reviews_continue_and_require_a_new_head_after_findings(lane, monkeypatch, tmp_path):
    monkeypatch.setattr(lane, "ROOT", tmp_path)
    policy = lane.POLICY
    pr = {"baseRefName": "main", "headRefName": "cursor/x", "headRefOid": SHA,
          "isCrossRepository": False, "isDraft": False, "state": "OPEN", "files": [{"path": CASE}]}
    monkeypatch.setitem(policy, "read", lambda command, *args: b"" if command[1] != "merge-base" else SHA.encode())
    monkeypatch.setitem(policy, "github", lambda *args: pr)
    monkeypatch.setitem(policy, "guard_diff", lambda args: ({CASE: 1}, 1))
    text = ""

    def codex_review(command, **kwargs):
        assert "FOLLOW-UPS:" in command[-1]
        assert "Earlier blocking finding" in command[-1]
        Path(command[command.index("-o") + 1]).write_text(text)

    monkeypatch.setattr(lane.subprocess, "run", codex_review)
    reviews = [{"head": str(n) * 40, "round": n, "result": "ISSUES", "text": "Earlier blocking finding"}
               for n in range(1, 5)]
    job = {"ticket": "HEA-123", "pr": 10, "status": "FINISHED", "paths": [CASE],
           "done_when": "Fixture passes.", "reviews": reviews}
    args = argparse.Namespace(pr=10, checkout=tmp_path, merge=False, model="gpt-6.2-sol", effort="medium")
    with ExitStack() as stack, pytest.raises(lane.Hold, match="no exact-head verdict"):
        lane.review_grok(args, [job], tmp_path, stack)
    assert len(reviews) == 4
    text = "Earlier blocking finding\nVERDICT: FINDINGS\n"
    with ExitStack() as stack:
        lane.review_grok(args, [job], tmp_path, stack)
    assert reviews[-1]["round"] == 5
    text = "VERDICT: CLEAN\n"
    with ExitStack() as stack, pytest.raises(lane.Hold, match="FINDINGS verdict is recorded"):
        lane.review_grok(args, [job], tmp_path, stack)
    pr["headRefOid"] = "b" * 40
    job["fix_builders"] = {pr["headRefOid"]: "codex"}
    with ExitStack() as stack, pytest.raises(lane.Hold, match="requires an independent reviewer"):
        lane.review_grok(args, [job], tmp_path, stack)
    job["fix_builders"][pr["headRefOid"]] = "claude"
    with ExitStack() as stack:
        lane.review_grok(args, [job], tmp_path, stack)
    assert reviews[-1]["round"] == 6 and reviews[-1]["result"] == "CLEAN"
