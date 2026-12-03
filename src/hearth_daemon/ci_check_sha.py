"""Verify required GitHub Actions jobs succeeded for a commit (via ``gh`` CLI)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

STUCK_QUEUE_MINUTES = 15

REQUIRED_JOBS: tuple[tuple[str, str], ...] = (
    ("CI", "install/uninstall scripts (bash -n, shellcheck)"),
    ("CI", "Python tests (pytest)"),
    ("macOS build (Hearth.app)", "Xcode Release build (adhoc)"),
)


def _parse_github_time(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _age_minutes(since: datetime | None, now: datetime) -> float | None:
    if since is None:
        return None
    return (now - since).total_seconds() / 60.0


@dataclass(frozen=True)
class JobLine:
    workflow: str
    job: str
    status: str
    detail: str

    def format_line(self) -> str:
        return f"{self.workflow} / {self.job}: {self.status} ({self.detail})"


@dataclass(frozen=True)
class CiShaReport:
    lines: tuple[JobLine, ...]
    exit_code: int
    summary: str

    def print_report(self) -> None:
        for line in self.lines:
            print(line.format_line())
        print(self.summary)


def _pick_latest_runs(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """One run per workflow name — prefer newest by ``updated_at``."""
    by_workflow: dict[str, dict[str, Any]] = {}
    for run in runs:
        wf = str(run.get("workflowName") or run.get("name") or "")
        if not wf:
            continue
        prev = by_workflow.get(wf)
        if prev is None:
            by_workflow[wf] = run
            continue
        cur_t = _parse_github_time(str(run.get("updated_at") or run.get("updatedAt") or ""))
        prev_t = _parse_github_time(str(prev.get("updated_at") or prev.get("updatedAt") or ""))
        if cur_t and prev_t and cur_t > prev_t:
            by_workflow[wf] = run
        elif cur_t and not prev_t:
            by_workflow[wf] = run
    return by_workflow


def _job_state(
    job: dict[str, Any] | None,
    run: dict[str, Any] | None,
    *,
    now: datetime,
    stuck_minutes: int = STUCK_QUEUE_MINUTES,
) -> tuple[str, str]:
    """Return (status_label, detail) for one required job slot."""
    if run is None:
        return "NOT DONE", "missing workflow run"
    run_id = run.get("databaseId") or run.get("id")
    if job is None:
        return "NOT DONE", f"missing job (run {run_id})"

    conclusion = str(job.get("conclusion") or "")
    status = str(job.get("status") or "")
    started = _parse_github_time(
        str(job.get("started_at") or job.get("startedAt") or "")
    )
    run_created = _parse_github_time(
        str(run.get("created_at") or run.get("createdAt") or "")
    )
    ref = str(job.get("name") or "")

    if conclusion == "success":
        return "PASS", "success"
    if conclusion in ("failure", "timed_out", "action_required"):
        return "NOT DONE", conclusion or status or "failed"
    if conclusion == "cancelled" or status == "completed" and conclusion == "cancelled":
        return "NOT DONE", "cancelled"
    if conclusion == "skipped":
        return "NOT DONE", "skipped"

    age_ref = started or run_created
    age = _age_minutes(age_ref, now)
    if status in ("queued", "waiting", "requested", "pending") and age is not None:
        if age > stuck_minutes:
            return "NOT DONE", f"stuck queued {age:.0f}m"
        return "RUNNING", f"queued {age:.0f}m"

    if status == "in_progress":
        return "RUNNING", "in_progress"

    if status == "completed" and not conclusion:
        return "NOT DONE", "completed without conclusion"
    if status == "completed" and conclusion not in ("success",):
        return "NOT DONE", conclusion or "unknown"

    return "RUNNING", status or "pending"


def evaluate_ci_runs(
    *,
    runs: list[dict[str, Any]],
    jobs_by_run_id: dict[int, list[dict[str, Any]]],
    now: datetime | None = None,
    required: tuple[tuple[str, str], ...] = REQUIRED_JOBS,
    stuck_minutes: int = STUCK_QUEUE_MINUTES,
) -> CiShaReport:
    now = now or datetime.now(timezone.utc)
    latest = _pick_latest_runs(runs)
    lines: list[JobLine] = []
    any_not_done = False
    any_running = False

    for workflow, job_name in required:
        run = latest.get(workflow)
        jobs: list[dict[str, Any]] = []
        if run is not None:
            rid = run.get("databaseId") or run.get("id")
            if isinstance(rid, int):
                jobs = jobs_by_run_id.get(rid, [])
            elif isinstance(rid, str) and rid.isdigit():
                jobs = jobs_by_run_id.get(int(rid), [])
        job = next((j for j in jobs if str(j.get("name")) == job_name), None)
        label, detail = _job_state(job, run, now=now, stuck_minutes=stuck_minutes)
        lines.append(JobLine(workflow, job_name, label, detail))
        if label == "NOT DONE":
            any_not_done = True
        elif label == "RUNNING":
            any_running = True

    if any_not_done:
        reasons = [ln.detail for ln in lines if ln.status == "NOT DONE"]
        reason = reasons[0] if len(reasons) == 1 else "; ".join(dict.fromkeys(reasons))
        return CiShaReport(
            tuple(lines),
            1,
            f"CI: NOT DONE ({reason})",
        )
    if any_running:
        return CiShaReport(tuple(lines), 2, "CI: RUNNING")
    return CiShaReport(tuple(lines), 0, "CI: PASS")


def default_gh_fetch(repo: str, sha: str) -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]]]:
    proc = subprocess.run(
        [
            "gh",
            "run",
            "list",
            "--repo",
            repo,
            "--commit",
            sha,
            "--limit",
            "40",
            "--json",
            "databaseId,workflowName,conclusion,status,createdAt,updatedAt,headSha",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "gh run list failed")
    runs: list[dict[str, Any]] = json.loads(proc.stdout or "[]")
    jobs_by_run: dict[int, list[dict[str, Any]]] = {}
    for run in runs:
        rid = run.get("databaseId")
        if not isinstance(rid, int):
            continue
        jproc = subprocess.run(
            ["gh", "api", f"repos/{repo}/actions/runs/{rid}/jobs", "--paginate"],
            check=False,
            capture_output=True,
            text=True,
        )
        if jproc.returncode != 0:
            jobs_by_run[rid] = []
            continue
        payload = json.loads(jproc.stdout or "{}")
        jobs_by_run[rid] = list(payload.get("jobs") or [])
    return runs, jobs_by_run


def check_sha(
    sha: str,
    *,
    repo: str,
    fetch: Callable[
        [str, str], tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]]]
    ],
    now: datetime | None = None,
) -> CiShaReport:
    runs, jobs_by_run = fetch(repo, sha)
    return evaluate_ci_runs(runs=runs, jobs_by_run_id=jobs_by_run, now=now)


def _default_repo() -> str:
    env = os.environ.get("HEARTH_GITHUB_REPO") or os.environ.get("GITHUB_REPOSITORY")
    if env:
        return env
    proc = subprocess.run(
        ["git", "config", "--get", "remote.origin.url"],
        capture_output=True,
        text=True,
        check=False,
    )
    url = (proc.stdout or "").strip()
    if url.endswith(".git"):
        url = url[:-4]
    if "github.com:" in url:
        return url.split("github.com:")[-1]
    if "github.com/" in url:
        return url.split("github.com/")[-1]
    return "davidsods/hearth"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify required GitHub Actions jobs for a commit SHA (uses gh CLI).",
    )
    parser.add_argument("sha", help="Git commit SHA (full or short)")
    parser.add_argument(
        "--repo",
        default=None,
        help="GitHub repo owner/name (default: origin remote or HEARTH_GITHUB_REPO)",
    )
    parser.add_argument(
        "--wait",
        type=int,
        metavar="MINUTES",
        default=0,
        help="Poll until PASS/NOT DONE or this many minutes elapse",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=45,
        help="Seconds between polls when --wait is set",
    )
    args = parser.parse_args(argv)
    repo = args.repo or _default_repo()
    deadline = time.monotonic() + args.wait * 60 if args.wait else None

    while True:
        try:
            report = check_sha(args.sha, repo=repo, fetch=default_gh_fetch)
        except RuntimeError as exc:
            print(f"CI: NOT DONE ({exc})", file=sys.stderr)
            return 1
        report.print_report()
        if report.exit_code != 2 or deadline is None:
            return report.exit_code
        if time.monotonic() >= deadline:
            return report.exit_code
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())