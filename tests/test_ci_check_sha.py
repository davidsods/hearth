"""CI check-sha evaluation (mocked gh JSON)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from hearth_daemon.ci_check_sha import (
    REQUIRED_JOBS,
    CiShaReport,
    _normalize_repo_slug,
    evaluate_ci_runs,
)


def _now() -> datetime:
    return datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _success_jobs(run_id: int) -> list[dict]:
    jobs = []
    for wf, name in REQUIRED_JOBS:
        _ = wf
        jobs.append({"name": name, "conclusion": "success", "status": "completed"})
    return jobs


def _ci_gate_jobs_ok() -> list[dict]:
    return [
        {
            "name": "hearth-nb tests (pytest)",
            "conclusion": "success",
            "status": "completed",
        },
        {
            "name": "Python dependency licenses (supply chain)",
            "conclusion": "success",
            "status": "completed",
        },
        {
            "name": "Privacy egress gate (hearth-nb + mock eval)",
            "conclusion": "success",
            "status": "completed",
        },
    ]


def test_pull_request_run_wins_over_green_push() -> None:
    """Open PR heads must not pass when only the push workflow succeeded."""
    now = _now()
    runs = [
        {
            "databaseId": 11,
            "workflowName": "CI",
            "event": "push",
            "updatedAt": "2026-01-01T11:10:00Z",
        },
        {
            "databaseId": 12,
            "workflowName": "CI",
            "event": "pull_request",
            "updatedAt": "2026-01-01T11:05:00Z",
        },
        {
            "databaseId": 13,
            "workflowName": "macOS build (Hearth.app)",
            "event": "pull_request",
            "updatedAt": "2026-01-01T11:05:00Z",
        },
    ]
    jobs = {
        11: _success_jobs(11),
        12: [
            {
                "name": "install/uninstall scripts (bash -n, shellcheck)",
                "conclusion": "success",
                "status": "completed",
            },
            {
                "name": "Python tests (pytest)",
                "conclusion": "failure",
                "status": "completed",
            },
            *_ci_gate_jobs_ok(),
        ],
        13: [
            {
                "name": "Xcode Release build (adhoc)",
                "conclusion": "success",
                "status": "completed",
            }
        ],
    }
    report = evaluate_ci_runs(runs=runs, jobs_by_run_id=jobs, now=now)
    assert report.exit_code == 1
    pytest_ln = next(ln for ln in report.lines if ln.job == "Python tests (pytest)")
    assert pytest_ln.status == "NOT DONE"
    assert "failure" in pytest_ln.detail


@pytest.mark.parametrize(
    ("conclusion", "exit_code"),
    [("success", 0), ("skipped", 1), ("neutral", 1), ("cancelled", 1), ("stale", 1)],
)
def test_only_success_is_green_beside_green_push(conclusion: str, exit_code: int) -> None:
    """A skipped PR job is not green, even beside a newer green push run for the same SHA."""
    sha = "a" * 40
    runs = [
        {
            "databaseId": run_id,
            "workflowName": workflow,
            "event": event,
            "headSha": sha,
            "status": "completed",
            "updatedAt": updated,
        }
        for run_id, workflow, event, updated in (
            (31, "CI", "push", "2026-01-01T11:10:00Z"),
            (32, "CI", "pull_request", "2026-01-01T11:05:00Z"),
            (33, "macOS build (Hearth.app)", "pull_request", "2026-01-01T11:05:00Z"),
        )
    ]
    pr_jobs = _success_jobs(32)
    target = next(job for job in pr_jobs if job["name"] == "Python tests (pytest)")
    target["conclusion"] = conclusion
    jobs = {31: _success_jobs(31), 32: pr_jobs, 33: _success_jobs(33)}

    report = evaluate_ci_runs(runs=runs, jobs_by_run_id=jobs, now=_now(), sha=sha)

    assert report.exit_code == exit_code
    line = next(ln for ln in report.lines if ln.job == "Python tests (pytest)")
    assert line.status == ("PASS" if conclusion == "success" else "NOT DONE")
    assert line.detail == conclusion


def test_pull_request_pending_beats_green_push() -> None:
    now = _now()
    runs = [
        {
            "databaseId": 21,
            "workflowName": "CI",
            "event": "push",
            "updatedAt": "2026-01-01T11:10:00Z",
        },
        {
            "databaseId": 22,
            "workflowName": "CI",
            "event": "pull_request",
            "status": "in_progress",
            "updatedAt": "2026-01-01T11:06:00Z",
        },
        {
            "databaseId": 23,
            "workflowName": "macOS build (Hearth.app)",
            "event": "pull_request",
            "updatedAt": "2026-01-01T11:06:00Z",
        },
    ]
    jobs = {
        21: _success_jobs(21),
        22: [
            {
                "name": "install/uninstall scripts (bash -n, shellcheck)",
                "conclusion": "success",
                "status": "completed",
            },
            {
                "name": "Python tests (pytest)",
                "status": "in_progress",
                "conclusion": None,
            },
            *_ci_gate_jobs_ok(),
        ],
        23: [
            {
                "name": "Xcode Release build (adhoc)",
                "conclusion": "success",
                "status": "completed",
            }
        ],
    }
    report = evaluate_ci_runs(runs=runs, jobs_by_run_id=jobs, now=now)
    assert report.exit_code == 2
    assert report.summary == "CI: RUNNING"


def test_all_required_jobs_pass() -> None:
    now = _now()
    runs = [
        {
            "databaseId": 101,
            "workflowName": "CI",
            "updatedAt": "2026-01-01T11:00:00Z",
        },
        {
            "databaseId": 102,
            "workflowName": "macOS build (Hearth.app)",
            "updatedAt": "2026-01-01T11:05:00Z",
        },
    ]
    jobs = {
        101: _success_jobs(101),
        102: [
            {
                "name": "Xcode Release build (adhoc)",
                "conclusion": "success",
                "status": "completed",
            }
        ],
    }
    report = evaluate_ci_runs(runs=runs, jobs_by_run_id=jobs, now=now)
    assert isinstance(report, CiShaReport)
    assert report.exit_code == 0
    assert report.summary == "CI: PASS"
    assert all(ln.status == "PASS" for ln in report.lines)


def test_missing_macos_run_not_done() -> None:
    now = _now()
    runs = [
        {
            "databaseId": 201,
            "workflowName": "CI",
            "updatedAt": "2026-01-01T11:00:00Z",
        },
    ]
    jobs = {201: _success_jobs(201)}
    report = evaluate_ci_runs(runs=runs, jobs_by_run_id=jobs, now=now)
    assert report.exit_code == 1
    assert "NOT DONE" in report.summary
    mac = next(ln for ln in report.lines if "macOS" in ln.workflow)
    assert mac.status == "NOT DONE"
    assert "missing" in mac.detail


def test_cancelled_job_not_done() -> None:
    now = _now()
    runs = [
        {
            "databaseId": 301,
            "workflowName": "CI",
            "updatedAt": "2026-01-01T11:00:00Z",
        },
        {
            "databaseId": 302,
            "workflowName": "macOS build (Hearth.app)",
            "updatedAt": "2026-01-01T11:05:00Z",
        },
    ]
    shell = {
        "name": "install/uninstall scripts (bash -n, shellcheck)",
        "conclusion": "success",
        "status": "completed",
    }
    pytest_job = {
        "name": "Python tests (pytest)",
        "conclusion": "success",
        "status": "completed",
    }
    xcode = {
        "name": "Xcode Release build (adhoc)",
        "conclusion": "cancelled",
        "status": "completed",
    }
    jobs = {301: [shell, pytest_job, *_ci_gate_jobs_ok()], 302: [xcode]}
    report = evaluate_ci_runs(runs=runs, jobs_by_run_id=jobs, now=now)
    assert report.exit_code == 1
    assert "cancelled" in report.summary


def test_stuck_queued_not_done() -> None:
    now = _now()
    created = (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = [
        {
            "databaseId": 401,
            "workflowName": "CI",
            "createdAt": created,
            "updatedAt": created,
        },
        {
            "databaseId": 402,
            "workflowName": "macOS build (Hearth.app)",
            "updatedAt": "2026-01-01T11:00:00Z",
        },
    ]
    jobs = {
        401: [
            {
                "name": "install/uninstall scripts (bash -n, shellcheck)",
                "status": "queued",
                "conclusion": None,
            },
            {
                "name": "Python tests (pytest)",
                "conclusion": "success",
                "status": "completed",
            },
            *_ci_gate_jobs_ok(),
        ],
        402: [
            {
                "name": "Xcode Release build (adhoc)",
                "conclusion": "success",
                "status": "completed",
            }
        ],
    }
    report = evaluate_ci_runs(runs=runs, jobs_by_run_id=jobs, now=now)
    assert report.exit_code == 1
    shell = next(ln for ln in report.lines if "shellcheck" in ln.job)
    assert "stuck" in shell.detail


def test_recent_queued_still_running_exit_2() -> None:
    now = _now()
    created = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = [
        {
            "databaseId": 501,
            "workflowName": "CI",
            "createdAt": created,
            "updatedAt": created,
        },
        {
            "databaseId": 502,
            "workflowName": "macOS build (Hearth.app)",
            "updatedAt": created,
        },
    ]
    jobs = {
        501: [
            {
                "name": "install/uninstall scripts (bash -n, shellcheck)",
                "conclusion": "success",
                "status": "completed",
            },
            {
                "name": "Python tests (pytest)",
                "status": "in_progress",
                "conclusion": None,
            },
            *_ci_gate_jobs_ok(),
        ],
        502: [
            {
                "name": "Xcode Release build (adhoc)",
                "conclusion": "success",
                "status": "completed",
            }
        ],
    }
    report = evaluate_ci_runs(runs=runs, jobs_by_run_id=jobs, now=now)
    assert report.exit_code == 2
    assert report.summary == "CI: RUNNING"


def test_gh_workflow_names_match_required_jobs() -> None:
    """Reproduce real ``gh run list`` workflowName values from David's Mac."""
    now = _now()
    runs = [
        {
            "databaseId": 47005133056,
            "workflowName": "CI",
            "status": "in_progress",
            "createdAt": "2026-12-03T00:39:57Z",
            "updatedAt": "2026-12-03T00:40:00Z",
        },
        {
            "databaseId": 47005132990,
            "workflowName": "macOS build (Hearth.app)",
            "status": "in_progress",
            "createdAt": "2026-12-03T00:39:57Z",
            "updatedAt": "2026-12-03T00:40:01Z",
        },
    ]
    jobs = {
        47005133056: [
            {
                "name": "install/uninstall scripts (bash -n, shellcheck)",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "name": "Python tests (pytest)",
                "status": "in_progress",
                "conclusion": None,
            },
            *_ci_gate_jobs_ok(),
        ],
        47005132990: [
            {
                "name": "Xcode Release build (adhoc)",
                "status": "queued",
                "conclusion": None,
                "startedAt": "2026-12-03T00:39:58Z",
            }
        ],
    }
    report = evaluate_ci_runs(
        runs=runs,
        jobs_by_run_id=jobs,
        now=now,
        repo="davidsods/hearth",
        sha="be32637bf2ce24c37f8f62c7db428536cbc97f8f",
    )
    assert report.exit_code == 2
    assert report.repo == "davidsods/hearth"
    shell = next(ln for ln in report.lines if "shellcheck" in ln.job)
    assert shell.status == "PASS"
    pytest_ln = next(ln for ln in report.lines if "pytest" in ln.job)
    assert pytest_ln.status == "RUNNING"


def test_missing_workflow_within_grace_is_running_not_not_done() -> None:
    now = _now()
    commit_time = now - timedelta(minutes=2)
    report = evaluate_ci_runs(
        runs=[],
        jobs_by_run_id={},
        now=now,
        commit_time=commit_time,
    )
    assert report.exit_code == 2
    assert all(ln.status == "RUNNING" for ln in report.lines)
    assert "awaiting workflow run" in report.lines[0].detail


def test_missing_workflow_after_grace_not_done() -> None:
    now = _now()
    commit_time = now - timedelta(minutes=30)
    report = evaluate_ci_runs(
        runs=[],
        jobs_by_run_id={},
        now=now,
        commit_time=commit_time,
    )
    assert report.exit_code == 1


def test_normalize_repo_from_ssh_remote() -> None:
    assert _normalize_repo_slug("git@github.com:davidsods/hearth.git") == "davidsods/hearth"
    assert _normalize_repo_slug("https://github.com/davidsods/hearth") == "davidsods/hearth"


def test_ci_check_sha_script_exists() -> None:
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts/ci-check-sha.sh"
    assert script.is_file()
    assert "hearth_nb_dev.ci_check_sha" in script.read_text(encoding="utf-8")