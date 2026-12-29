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
    monkeypatch.setitem(policy, "route", lambda paths, safety: "agent")
    monkeypatch.setitem(policy, "preflight", lambda paths, ticket: None)
    monkeypatch.setitem(policy, "github", lambda *a: {"commit": {"sha": SHA}})
    monkeypatch.setitem(policy, "acquire_build", lambda paths, stack: "slot-1")
    monkeypatch.setitem(policy, "paths_match", lambda paths, kind: False)
    args = argparse.Namespace(ticket="HEA-123", paths=["scripts/x.py", CASE], prompt=scope,
                          safety="normal")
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
    assert "NEW hermetic (mock) eval case for HEA-123" in text
    assert "evals/features/" in text and "evals/roundtrip/" in text and "hearth-nb/evals/" in text
    assert "never evals/baselines/" in text
    assert "ci-check-feature-ticket-case.py" in text
    assert "Include HEA-123 in the PR title" in text
    assert "Never edit an existing eval dataset" in text
    assert "only at a new eval case path that is itself one of the allowed paths" in text
    assert "Never create files outside the allowed paths" in text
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


def test_submit_stores_done_when_from_spec(lane, monkeypatch, tmp_path):
    args, _ = _setup(lane, monkeypatch, tmp_path, uncapped=True)
    specs = tmp_path / "continuous" / "specs"
    specs.mkdir(parents=True)
    (specs / "HEA-123.json").write_text('{"done_when": "Component only. Routing remains follow-up work."}')
    jobs = []
    _submit(lane, args, tmp_path, jobs)
    assert jobs[0]["done_when"] == "Component only. Routing remains follow-up work."
    assert jobs[0]["paths"] == ["scripts/x.py", CASE]


def test_done_when_falls_back_to_scope_text(lane, monkeypatch, tmp_path):
    monkeypatch.setattr(lane, "ROOT", tmp_path / "repo")
    text = "Ticket: HEA-9\n\nDone when: Port the finder.\nRouting remains follow-up work.\n\nNo refactors. Non-test changes stay within 400 lines.\n"
    assert lane.approved_done_when("HEA-9", text) == "Port the finder. Routing remains follow-up work."


def test_review_scope_uses_stored_done_when_and_paths(lane):
    text = lane.review_scope_text({"ticket": "HEA-548", "paths": ["a.py", "b.yaml"],
                                   "done_when": "Routing remains follow-up work."})
    assert "Approved paths: a.py, b.yaml." in text
    assert "Approved done_when: Routing remains follow-up work." in text
    assert "Judge findings against this approved scope" in text
    assert "Only a genuinely blocking correctness, security, or scope regression makes the verdict ISSUES" in text


def test_existing_job_picks_up_done_when_from_spec(lane, monkeypatch, tmp_path):
    monkeypatch.setattr(lane, "ROOT", tmp_path / "repo")
    specs = tmp_path / "continuous" / "specs"
    specs.mkdir(parents=True)
    (specs / "HEA-548.json").write_text('{"done_when": "Natural-language routing remains follow-up work."}')
    text = lane.review_scope_text({"ticket": "HEA-548", "paths": ["evals/features/x.yaml"]})
    assert "Approved done_when: Natural-language routing remains follow-up work." in text
    assert "Approved paths: evals/features/x.yaml." in text


def test_scope_done_when_keeps_later_paragraphs_and_ignores_empty(lane, monkeypatch, tmp_path):
    monkeypatch.setattr(lane, "ROOT", tmp_path / "repo")
    text = ("Done when: First paragraph.\n\nSecond paragraph stays.\n\n"
            "Add a NEW eval case at evals/features/x.yaml.\n")
    assert lane.approved_done_when("HEA-404", text) == "First paragraph. Second paragraph stays."
    empty = "Done when:\n\nAdd a NEW eval case at evals/features/x.yaml.\n"
    assert lane.approved_done_when("HEA-404", empty) == ""
