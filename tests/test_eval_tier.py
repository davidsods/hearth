"""Offline tests for the named eval entry points."""

import json
import os
import runpy
import shutil
import subprocess
import sys
import venv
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
        if path.name in {
            "injection-suite.yaml",
            "hea97-calendar-write.yaml",
            "hea92-contacts.yaml",
            "reliability-research.yaml",
        }:
            continue  # custom evaluators; registered in hearth_nb_dev.eval (HEA-213, HEA-97, HEA-92, HEA-98)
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


def fake_postmerge_run(monkeypatch, host):
    """Stub the eval to log one connection; run the real egress summarize."""
    real_run = subprocess.run
    evals = []

    def run(cmd, **kwargs):
        if "summarize" in cmd:
            return real_run(cmd, **kwargs)
        evals.append((cmd, kwargs["env"]))
        if host:
            row = {"ts": "2026-01-01T00:00:00Z", "host": host, "port": 11434, "pid": 1}
            Path(kwargs["env"]["HEARTH_EGRESS_LOG"]).write_text(json.dumps(row) + "\n")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    return evals


def test_postmerge_runs_both_hook_models(monkeypatch, tmp_path):
    evals = fake_postmerge_run(monkeypatch, "127.0.0.1")
    assert TIER["postmerge"](tmp_path) == 0
    assert [env["HEARTH_OLLAMA_MODEL"] for _, env in evals] == ["llama3.2", "gpt-oss:20b"]
    assert all(cmd[3:] == list(TIER["POSTMERGE_ARGS"]) for cmd, _ in evals)
    assert all("/usr/sbin" in env["PATH"].split(":") for _, env in evals)


@pytest.mark.parametrize("host", ["93.184.216.34", None])
def test_postmerge_fails_on_egress_or_missing_log(monkeypatch, tmp_path, host):
    evals = fake_postmerge_run(monkeypatch, host)
    assert TIER["postmerge"](tmp_path) == 1
    assert len(evals) == 2


def test_nightly_trend_appends(tmp_path):
    path = tmp_path / "trends" / "nightly.jsonl"
    append = TIER["append_trend"]
    append(path, sha="abc", suite="default.yaml", passed=3, n=4, duration=1.5)
    append(path, sha="def", suite="v2.yaml", passed=0, n=0, duration=0.5)
    first, second = map(json.loads, path.read_text().splitlines())
    assert datetime.fromisoformat(first.pop("date")).utcoffset().total_seconds() == 0
    assert first == dict(git_sha="abc", suite="default.yaml", pass_rate=0.75, n=4, duration=1.5)
    assert second["git_sha"] == "def" and second["pass_rate"] is None


def test_nightly_local_runs_isolated_nb_suite_and_records_score(monkeypatch, tmp_path):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("HEARTH_EVAL_HERMETIC_ONLY", "1")
    calls = []

    def run(command, *, cwd, env, check):
        calls.append(command)
        assert not check
        assert env["HOME"] == str(cwd / "home")
        assert env["HEARTH_USER_TIMEZONE"] == "UTC"
        assert env["HEARTH_OLLAMA_BASE_URL"] == "http://127.0.0.1:11434/v1"
        assert env["HEARTH_OLLAMA_MODEL"] == "nanbeige/Nanbeige4.3-3B:q6_k"
        assert "HTTPS_PROXY" not in env and "HEARTH_EVAL_HERMETIC_ONLY" not in env
        if "hearth_nb.eval" in command:
            assert "--mock" not in command
            assert str(TIER["NIGHTLY_LOCAL_SUITE"]) in command
            attempt = cwd / "hearth-eval-attempt"
            attempt.mkdir()
            (attempt / "run-summary.json").write_text(json.dumps({"passed": 12, "total": 15}))
            Path(env["HEARTH_EGRESS_LOG"]).write_text("fixture egress log")
            return subprocess.CompletedProcess(command, 1)
        assert "summarize" in command
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    trend = tmp_path / "trend.jsonl"
    assert TIER["nightly_local"](tmp_path / "work", trend, "abc", Path(sys.executable)) == 1
    assert len(calls) == 2
    row = json.loads(trend.read_text())
    assert row["n"] == 15 and row["pass_rate"] == 0.8
    assert row["suite"] not in TIER["SMOKE_CASES"]


def test_default_make_nightly_runs_nb_children_in_the_nb_eval_environment(tmp_path):
    shutil.copy(ROOT / "Makefile", tmp_path)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts" / "eval-tier.py", scripts)
    for name in (".venv", ".venv-hearth-nb-eval"):
        venv.create(tmp_path / name, symlinks=True)
    nb_python = tmp_path / ".venv-hearth-nb-eval/bin/python"
    nb_site = Path(subprocess.check_output(
        [str(nb_python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True,
    ).strip())
    (nb_site / "nb_eval_dependency.py").touch()

    # Run the real Make recipe and subprocesses with a synthetic model-eval entry point.
    nb = tmp_path / "hearth-nb-dev/src/hearth_nb"
    nb.mkdir(parents=True)
    (nb / "__init__.py").touch()
    (nb / "eval.py").write_text(
        "import nb_eval_dependency\n"
        "import os\n"
        "from pathlib import Path\n"
        "attempt = Path('hearth-eval-attempt')\n"
        "attempt.mkdir()\n"
        "(attempt / 'run-summary.json').write_text('{\"passed\": 1, \"total\": 1}')\n"
        "Path(os.environ['HEARTH_EGRESS_LOG']).write_text('synthetic loopback connection')\n"
    )
    offline_nb = tmp_path / "hearth-nb/src/hearth_nb"
    offline_nb.mkdir(parents=True)
    (offline_nb / "egress.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "def maybe_install_egress_logger():\n"
        "    return Path(sys.prefix).name == '.venv'\n"
        "def stop_egress_sampler():\n"
        "    pass\n"
        "def summarize(log):\n"
        "    return 0\n"
        "if __name__ == '__main__':\n"
        "    import nb_eval_dependency\n"
    )
    (nb / "egress.py").symlink_to(offline_nb / "egress.py")

    trend = tmp_path / "trend.jsonl"
    env = {**os.environ, "HEARTH_EVAL_TREND_FILE": str(trend)}
    for key in ("PYTHON", "PYTHONPATH", "MAKEFLAGS", "MAKEOVERRIDES"):
        env.pop(key, None)
    env["GIT_DIR"] = subprocess.check_output(["git", "rev-parse", "--absolute-git-dir"], cwd=ROOT, text=True).strip()
    result = subprocess.run(["make", "eval-nightly"], cwd=tmp_path, env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr
    row = json.loads(trend.read_text())
    assert row["suite"] == "hea216-simulated-user.yaml"
    assert row["n"] == 1 and row["pass_rate"] == 1
