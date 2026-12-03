"""CI check-sha evaluation (mocked gh JSON)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hearth_daemon.ci_check_sha import (
    REQUIRED_JOBS,
    CiShaReport,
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
    jobs = {301: [shell, pytest_job], 302: [xcode]}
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


def test_ci_check_sha_script_exists() -> None:
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts/ci-check-sha.sh"
    assert script.is_file()
    assert "hearth_daemon.ci_check_sha" in script.read_text(encoding="utf-8")