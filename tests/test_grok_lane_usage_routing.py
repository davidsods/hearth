"""The dispatcher can use all three slots with the default Grok Build model."""

import argparse
import importlib.util
import tomllib
from contextlib import ExitStack
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40


@pytest.fixture
def lane():
    spec = importlib.util.spec_from_file_location("grok_lane", ROOT / "scripts/grok-lane.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_lane_allows_three_concurrent_jobs():
    with (ROOT / "grok-lane.toml").open("rb") as config_file:
        config = tomllib.load(config_file)
    assert config["enabled"] is True
    assert config["maximum_concurrent"] == 3


def test_payload_uses_composer_without_fast(lane):
    payload = lane.payload("HEA-123", "Synthetic scope", ["scripts/example.py"], SHA, "bc-example")
    assert payload["model"] == {"id": "composer-2.5", "params": [{"id": "fast", "value": "false"}]}


def test_submit_admits_third_active_job_and_holds_fourth(lane, monkeypatch, tmp_path):
    monkeypatch.setattr(lane, "ROOT", tmp_path / "repo")
    scopes = tmp_path / "grok-scopes"
    scopes.mkdir()
    prompt = scopes / "scope.md"
    prompt.write_text("Synthetic scope.\n")
    monkeypatch.setitem(lane.POLICY, "preflight", lambda paths, ticket: None)
    monkeypatch.setitem(lane.POLICY, "github", lambda *args: {"commit": {"sha": SHA}})
    monkeypatch.setitem(lane.POLICY, "check_new_evals", lambda checkout, paths: None)
    monkeypatch.setitem(lane.POLICY, "acquire_build", lambda paths, stack: "slot-3")
    sent = []

    def fake_api(path, key, payload):
        sent.append(payload)
        return {"agent": {"id": payload["agentId"]}, "run": {"id": "run-" + "1" * 36}}

    monkeypatch.setattr(lane, "api", fake_api)
    jobs = [{"ticket": f"HEA-{number}", "active": True, "week": lane.week(), "reserve": 100000}
            for number in (121, 122)]
    args = argparse.Namespace(ticket="HEA-123", paths=["scripts/example.py"], prompt=prompt, safety="normal",
                              model="composer-2.5", fast="false")
    with ExitStack() as stack:
        lane.submit(args, "test-key", tmp_path, jobs, stack)
    assert len(jobs) == 3 and all(job["active"] for job in jobs)
    assert jobs[-1]["status"] == "SUBMITTED"

    args.ticket = "HEA-124"
    with ExitStack() as stack, pytest.raises(lane.Hold, match="concurrency cap"):
        lane.submit(args, "test-key", tmp_path, jobs, stack)
    assert len(jobs) == 3
    assert len(sent) == 1
