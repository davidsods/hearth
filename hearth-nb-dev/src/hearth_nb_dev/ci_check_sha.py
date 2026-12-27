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
MISSING_RUN_GRACE_MINUTES = 5

REQUIRED_JOBS: tuple[tuple[str, str], ...] = (
    ("CI", "install/uninstall scripts (bash -n, shellcheck)"),
    ("CI", "Python tests (pytest)"),
    ("CI", "hearth-nb tests (pytest)"),
    ("CI", "Python dependency licenses (supply chain)"),
    ("CI", "Privacy egress gate (hearth-nb + mock eval)"),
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
    repo: str = ""
    sha: str = ""

    def print_report(self) -> None:
        if self.repo and self.sha:
            print(f"CI check: {self.repo} @ {self.sha}")
        for line in self.lines:
            print(line.format_line())
        print(self.summary)


def _run_event(run: dict[str, Any]) -> str:
    return str(run.get("event") or "")


def _newest_run(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not candidates:
        return None
    best = candidates[0]
    for run in candidates[1:]:
        cur_t = _parse_github_time(str(run.get("updated_at") or run.get("updatedAt") or ""))
        prev_t = _parse_github_time(str(best.get("updated_at") or best.get("updatedAt") or ""))
        if cur_t and prev_t and cur_t > prev_t:
            best = run
        elif cur_t and not prev_t:
            best = run
    return best


def _pick_latest_runs(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """One run per workflow — prefer ``pull_request`` over ``push`` when both exist."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        wf = str(run.get("workflowName") or run.get("name") or "")
        if not wf:
            continue
        grouped.setdefault(wf, []).append(run)

    selected: dict[str, dict[str, Any]] = {}
    for wf, group in grouped.items():
        pr_runs = [r for r in group if _run_event(r) == "pull_request"]
        if pr_runs:
            chosen = _newest_run(pr_runs)
        else:
            chosen = _newest_run(group)
        if chosen is not None:
            selected[wf] = chosen
    return selected


def _missing_workflow_detail(
    *,
    now: datetime,
    commit_time: datetime | None,
    grace_minutes: int,
) -> tuple[str, str]:
    if commit_time is not None:
        age = _age_minutes(commit_time, now)
        if age is not None and age < grace_minutes:
            return "RUNNING", f"awaiting workflow run ({age:.0f}m since commit)"
    return "NOT DONE", "missing workflow run"


def _job_state(
    job: dict[str, Any] | None,
    run: dict[str, Any] | None,
    *,
    now: datetime,
    commit_time: datetime | None = None,
    stuck_minutes: int = STUCK_QUEUE_MINUTES,
    missing_grace_minutes: int = MISSING_RUN_GRACE_MINUTES,
) -> tuple[str, str]:
    """Return (status_label, detail) for one required job slot."""
    if run is None:
        return _missing_workflow_detail(
            now=now, commit_time=commit_time, grace_minutes=missing_grace_minutes
        )
    run_id = run.get("databaseId") or run.get("id")
    run_status = str(run.get("status") or "")
    if job is None:
        if run_status in ("queued", "in_progress", "waiting", "pending", "requested"):
            return "RUNNING", f"awaiting job (run {run_id})"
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
    commit_time: datetime | None = None,
    required: tuple[tuple[str, str], ...] = REQUIRED_JOBS,
    stuck_minutes: int = STUCK_QUEUE_MINUTES,
    missing_grace_minutes: int = MISSING_RUN_GRACE_MINUTES,
    repo: str = "",
    sha: str = "",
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
        label, detail = _job_state(
            job,
            run,
            now=now,
            commit_time=commit_time,
            stuck_minutes=stuck_minutes,
            missing_grace_minutes=missing_grace_minutes,
        )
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
            repo=repo,
            sha=sha,
        )
    if any_running:
        return CiShaReport(tuple(lines), 2, "CI: RUNNING", repo=repo, sha=sha)
    return CiShaReport(tuple(lines), 0, "CI: PASS", repo=repo, sha=sha)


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
            "databaseId,workflowName,event,conclusion,status,createdAt,updatedAt,headSha",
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


def _normalize_repo_slug(repo: str) -> str:
    text = repo.strip()
    if text.endswith(".git"):
        text = text[:-4]
    if text.startswith("git@"):
        text = text.removeprefix("git@")
    if "github.com:" in text:
        return text.split("github.com:")[-1].strip("/")
    if "github.com/" in text:
        return text.split("github.com/")[-1].strip("/")
    return text


def resolve_full_sha(sha: str, repo: str) -> str:
    """Expand short SHAs — ``gh run list --commit`` requires a full hash."""
    candidate = sha.strip()
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", f"{candidate}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        full = (proc.stdout or "").strip()
        if full:
            return full
    api = subprocess.run(
        ["gh", "api", f"repos/{repo}/commits/{candidate}", "--jq", ".sha"],
        capture_output=True,
        text=True,
        check=False,
    )
    if api.returncode == 0:
        full = (api.stdout or "").strip()
        if full:
            return full
    return candidate


def commit_time_utc(full_sha: str, repo: str) -> datetime | None:
    proc = subprocess.run(
        ["git", "show", "-s", "--format=%cI", full_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return _parse_github_time((proc.stdout or "").strip())
    api = subprocess.run(
        [
            "gh",
            "api",
            f"repos/{repo}/commits/{full_sha}",
            "--jq",
            ".commit.committer.date",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if api.returncode == 0:
        return _parse_github_time((api.stdout or "").strip())
    return None


def check_sha(
    sha: str,
    *,
    repo: str,
    fetch: Callable[
        [str, str], tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]]]
    ],
    now: datetime | None = None,
    commit_time: datetime | None = None,
) -> CiShaReport:
    slug = _normalize_repo_slug(repo)
    full_sha = resolve_full_sha(sha, slug)
    if commit_time is None:
        commit_time = commit_time_utc(full_sha, slug)
    runs, jobs_by_run = fetch(slug, full_sha)
    return evaluate_ci_runs(
        runs=runs,
        jobs_by_run_id=jobs_by_run,
        now=now,
        commit_time=commit_time,
        repo=slug,
        sha=full_sha,
    )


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
    if url:
        return _normalize_repo_slug(url)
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
    repo = _normalize_repo_slug(args.repo or _default_repo())
    deadline = time.monotonic() + args.wait * 60 if args.wait else None

    while True:
        try:
            report = check_sha(args.sha, repo=repo, fetch=default_gh_fetch)
        except RuntimeError as exc:
            print(f"CI check: {repo} @ {args.sha}", file=sys.stderr)
            print(f"CI: NOT DONE ({exc})", file=sys.stderr)
            return 1
        report.print_report()

        def _keep_waiting(rep: CiShaReport) -> bool:
            if rep.exit_code == 2:
                return True
            if rep.exit_code == 1:
                return any(
                    ln.status == "RUNNING" or "awaiting" in ln.detail.lower()
                    for ln in rep.lines
                )
            return False

        if deadline is None or not _keep_waiting(report):
            return report.exit_code
        if time.monotonic() >= deadline:
            return report.exit_code
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())