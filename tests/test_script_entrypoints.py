"""HEA-577: scripts must run the real module, not a hearth_daemon compatibility shim.

``python -m`` on a shim only imports the real module, so its main() never runs and it exits 0.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from hearth_nb_dev.ci_check_sha import REQUIRED_JOBS

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40

_FAKE_GH = """#!{python}
import json, os, sys
args = sys.argv[1:]
status, conclusion = os.environ["FAKE_CI_STATE"].split(",")
jobs = json.loads(os.environ["FAKE_CI_JOBS"])
if args[:2] == ["run", "list"]:
    print(json.dumps([
        {{"databaseId": i, "workflowName": wf, "name": wf, "event": "pull_request", "status": status,
          "conclusion": conclusion, "headSha": "{sha}", "createdAt": "2026-01-01T00:00:00Z",
          "updatedAt": "2026-01-01T00:00:00Z", "startedAt": "2026-01-01T00:00:00Z", "url": ""}}
        for i, wf in enumerate(jobs, 1)
    ]))
elif args[0] == "api" and args[1].endswith("/jobs"):
    names = list(jobs.values())[int(args[1].split("/")[-2]) - 1]
    print(json.dumps({{"jobs": [{{"name": n, "status": status, "conclusion": conclusion}} for n in names]}}))
elif args[0] == "api":
    print("{sha}")
else:
    sys.exit(f"unexpected gh call: {{args}}")
"""


def _run_ci_check(tmp_path: Path, state: str) -> subprocess.CompletedProcess[str]:
    gh = tmp_path / "gh"
    gh.write_text(_FAKE_GH.format(python=sys.executable, sha=SHA))
    gh.chmod(0o755)
    (tmp_path / "python3").symlink_to(sys.executable)
    jobs: dict[str, list[str]] = {}
    for workflow, name in REQUIRED_JOBS:
        jobs.setdefault(workflow, []).append(name)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "FAKE_CI_STATE": state,
        "FAKE_CI_JOBS": json.dumps(jobs),
    }
    return subprocess.run(
        ["bash", str(ROOT / "scripts/ci-check-sha.sh"), SHA, "--repo", "example/hearth"],
        capture_output=True, text=True, env=env, timeout=60,
    )


@pytest.mark.parametrize(
    ("state", "code", "verdict"),
    [("completed,success", 0, "CI: PASS"), ("in_progress,", 2, "CI: RUNNING"), ("completed,failure", 1, "CI: ")],
)
def test_ci_check_script_reports_the_real_result(tmp_path: Path, state: str, code: int, verdict: str) -> None:
    result = _run_ci_check(tmp_path, state)
    assert result.returncode == code, result.stdout + result.stderr
    assert verdict in result.stdout


def test_no_script_runs_a_compatibility_shim() -> None:
    shims = {
        path.stem
        for path in (ROOT / "src/hearth_daemon").glob("*.py")
        if path.read_text(encoding="utf-8").startswith('"""Compatibility shim')
    }
    assert "ci_check_sha" in shims
    bad = [
        f"{path.relative_to(ROOT)}: {module}"
        for folder in ("scripts", ".github/workflows")
        for path in sorted((ROOT / folder).rglob("*"))
        if path.is_file()
        for module in re.findall(r"-m\s+hearth_daemon\.(\w+)", path.read_text(encoding="utf-8", errors="ignore"))
        if module in shims
    ]
    assert bad == []


def test_gate_requires_every_ci_job() -> None:
    """A job added to ci.yml must also be waited for before a merge."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    jobs = {job["name"] for job in workflow["jobs"].values()}
    required = {name for workflow_name, name in REQUIRED_JOBS if workflow_name == workflow["name"]}
    assert required == jobs
