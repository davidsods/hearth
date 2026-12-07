"""Offline tests for the named eval entry points."""

import json
import runpy
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from hearth_daemon.eval.baseline import is_never_flaky_exempt
from hearth_daemon.eval.loader import load_dataset
from hearth_daemon.eval.runner import expected_skip_from_metadata

ROOT = Path(__file__).resolve().parents[1]
TIER = runpy.run_path(str(ROOT / "scripts" / "eval-tier.py"))


@pytest.mark.parametrize("tier", ["smoke", "postmerge", "nightly"])
def test_parse_tiers(tier):
    assert TIER["parse_args"]([tier]).tier == tier


@pytest.mark.parametrize("args", [[], ["full"], ["nightly", "--write-baseline-metrics"]])
def test_parse_rejects_unknown_args(args):
    with pytest.raises(SystemExit, match="2"):
        TIER["parse_args"](args)


def test_smoke_cases_exist_and_include_existing_hermetic_safety_mocks(monkeypatch):
    monkeypatch.setenv("HEARTH_EVAL_HERMETIC_ONLY", "1")
    selections = TIER["SMOKE_CASES"]
    assert set(selections) <= {p.name for p in (ROOT / "evals").glob("*.yaml")}
    for path in (ROOT / "evals").glob("*.yaml"):
        cases = {case.name: case.metadata or {} for case in load_dataset(path).cases}
        selected = set(selections.get(path.name, {}))
        assert selected <= cases.keys()
        assert all(not expected_skip_from_metadata(cases[name])[0] for name in selected)
        assert {
            name for name, meta in cases.items()
            if is_never_flaky_exempt(name)
            and {"mock_reply", "mock_call_tools"} & meta.keys()
            and not expected_skip_from_metadata(meta)[0]
        } <= selected


def test_smoke_test_nodes_exist():
    subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-p", "no:cacheprovider",
         "-q", *TIER["SMOKE_TESTS"]],
        cwd=ROOT, check=True, capture_output=True, text=True,
    )


def test_postmerge_runs_both_hook_models(monkeypatch, tmp_path):
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    assert TIER["postmerge"](tmp_path) == 0
    assert [call.kwargs["env"]["HEARTH_OLLAMA_MODEL"]
            for call in run.call_args_list] == ["llama3.2", "gpt-oss:20b"]
    assert all(call.args[0][3:] == list(TIER["POSTMERGE_ARGS"]) for call in run.call_args_list)


def test_nightly_trend_appends(tmp_path):
    path = tmp_path / "trends" / "nightly.jsonl"
    append = TIER["append_trend"]
    append(path, sha="abc", suite="default.yaml", passed=3, n=4, duration=1.5)
    append(path, sha="def", suite="v2.yaml", passed=0, n=0, duration=0.5)
    first, second = map(json.loads, path.read_text().splitlines())
    assert datetime.fromisoformat(first.pop("date")).utcoffset().total_seconds() == 0
    assert first == dict(git_sha="abc", suite="default.yaml", pass_rate=0.75, n=4, duration=1.5)
    assert second["git_sha"] == "def" and second["pass_rate"] is None
