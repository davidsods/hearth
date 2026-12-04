"""CLI for the serialized eval queue.

``hearth eval queue`` lists pending, running, and finished jobs.
``hearth eval enqueue`` adds one job (locally, or onto ``origin/eval-inbox``).
``hearth eval work`` drains the queue one job at a time.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

from hearth_daemon.eval.queue import (
    INBOX_BRANCH,
    EvalJob,
    EvalQueue,
    EvalQueueError,
    HearthEvalRunner,
    format_queue_report,
    hearth_eval_is_running,
    make_crash_runner,
    make_fake_runner,
    make_hold_runner,
    publish_inbox_job,
)

USAGE = """\
usage: hearth eval queue
       hearth eval enqueue --git-ref REF --suite SUITE --model MODEL --repeat N [--publish]
       hearth eval work [--import-inbox] [--runner real|fake|crash|hold]
"""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        print(USAGE, end="")
        return 0
    command, rest = args[0], args[1:]
    try:
        if command == "queue":
            return _cmd_list(rest)
        if command == "enqueue":
            return _cmd_enqueue(rest)
        if command == "work":
            return _cmd_work(rest)
    except (EvalQueueError, ValueError) as exc:
        print(f"eval queue: {exc}", file=sys.stderr)
        return 1
    print(USAGE, end="", file=sys.stderr)
    return 2


def _cmd_list(argv: list[str]) -> int:
    parser = _common_parser("hearth eval queue")
    parser.add_argument("--json", action="store_true", help="Print the job rows as JSON.")
    args = parser.parse_args(argv)
    with _open(args) as queue:
        jobs = queue.list_jobs()
    if args.json:
        print(json.dumps([_job_dict(job) for job in jobs], indent=2))
        return 0
    sys.stdout.write(format_queue_report(jobs))
    return 0


def _cmd_enqueue(argv: list[str]) -> int:
    parser = _common_parser("hearth eval enqueue")
    parser.add_argument("--git-ref", required=True, help="Commit, branch, or tag to evaluate.")
    parser.add_argument("--suite", required=True, help="default, v2, poisoned-history, or a dataset path.")
    parser.add_argument("--model", required=True, help="Ollama model name passed to the eval.")
    parser.add_argument("--repeat", required=True, type=int, help="Per-case repeat count (>= 1).")
    parser.add_argument("--id", dest="job_id", default=None, help="Optional stable job id.")
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Push the job JSON to origin/eval-inbox for the Mac post-merge poller. Does not use SSH.",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Insert into the local SQLite queue. This is the default unless --publish is set.",
    )
    parser.add_argument("--remote", default=os.environ.get("HEARTH_EVAL_INBOX_REMOTE", "origin"))
    parser.add_argument("--inbox-branch", default=os.environ.get("HEARTH_EVAL_INBOX_BRANCH", INBOX_BRANCH))
    args = parser.parse_args(argv)
    if args.repeat < 1:
        print("eval queue: repeat must be >= 1", file=sys.stderr)
        return 2
    local = args.local or not args.publish
    job_id = args.job_id
    if local:
        with _open(args) as queue:
            job, created = queue.enqueue(
                git_ref=args.git_ref,
                suite=args.suite,
                model=args.model,
                repeat=args.repeat,
                job_id=job_id,
            )
        job_id = job.id
        print(f"enqueued {job.id}" if created else f"already queued {job.id}")
    if args.publish:
        payload = {
            "id": job_id or args.job_id or str(uuid.uuid4()),
            "git_ref": args.git_ref.strip(),
            "suite": args.suite.strip(),
            "model": args.model.strip(),
            "repeat": args.repeat,
        }
        location = publish_inbox_job(
            _repo(args),
            payload,
            remote=args.remote,
            branch=args.inbox_branch,
        )
        print(f"published {payload['id']} to {location}")
    return 0


def _cmd_work(argv: list[str]) -> int:
    parser = _common_parser("hearth eval work")
    parser.add_argument(
        "--import-inbox",
        action="store_true",
        help="Import jobs from the state-dir inbox, origin/eval-inbox, and tracked eval-queue/inbox files.",
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="Do not git fetch the inbox ref (the caller already fetched).",
    )
    parser.add_argument(
        "--runner",
        choices=("real", "fake", "crash", "hold"),
        default=os.environ.get("HEARTH_EVAL_QUEUE_RUNNER", "real"),
        help="real runs scripts/hearth-eval.sh. fake, crash, and hold are for tests.",
    )
    parser.add_argument("--sleep-ms", type=int, default=0, help="fake runner pause per job.")
    parser.add_argument("--hold-seconds", type=float, default=60.0, help="hold runner sleep.")
    parser.add_argument("--ready-file", type=Path, default=None, help="hold runner writes the job id here.")
    parser.add_argument("--inbox-branch", default=os.environ.get("HEARTH_EVAL_INBOX_BRANCH", INBOX_BRANCH))
    parser.add_argument("--remote", default=os.environ.get("HEARTH_EVAL_INBOX_REMOTE", "origin"))
    args = parser.parse_args(argv)
    if args.runner not in {"real", "fake", "crash", "hold"}:
        print("eval queue: unknown runner", file=sys.stderr)
        return 2
    repo = _repo(args)
    state = _state_dir(args)
    inbox_ref = f"{args.remote}/{args.inbox_branch}"
    with _open(args) as queue:
        imported = 0
        if args.import_inbox:
            if not args.no_fetch and (repo / ".git").exists():
                from hearth_daemon.eval.queue import _git

                _git(
                    repo,
                    "fetch",
                    "--quiet",
                    args.remote,
                    f"+refs/heads/{args.inbox_branch}:refs/remotes/{args.remote}/{args.inbox_branch}",
                )
            imported = queue.import_inboxes(
                repo=repo if (repo / ".git").exists() else None,
                ref=inbox_ref,
                state_inbox=state / "eval-queue" / "inbox",
            )
        runner = _runner_for(args, queue=queue, repo=repo)
        busy = hearth_eval_is_running if args.runner == "real" else (lambda: False)
        result = queue.drain(runner, already_running=busy, repo=repo)
        result.imported = imported
        print(result.line())
    return 0


def _runner_for(args: argparse.Namespace, *, queue: EvalQueue, repo: Path):
    if args.runner == "fake":
        return make_fake_runner(repo if (repo / ".git").exists() else None, sleep_ms=args.sleep_ms)
    if args.runner == "crash":
        return make_crash_runner()
    if args.runner == "hold":
        return make_hold_runner(seconds=args.hold_seconds, ready_file=args.ready_file)
    script_env = os.environ.get("HEARTH_EVAL_SCRIPT")
    script = Path(script_env) if script_env else repo / "scripts" / "hearth-eval.sh"
    return HearthEvalRunner(repo=repo, script=script, queue=queue)


def _common_parser(prog: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument("--db", type=Path, default=None, help="SQLite path (default: state dir eval-queue/queue.sqlite).")
    parser.add_argument("--results-dir", type=Path, default=None)
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--repo", type=Path, default=None, help="Git checkout used to resolve refs. Defaults to HEARTH_REPO or cwd.")
    return parser


def _state_dir(args: argparse.Namespace) -> Path:
    if args.state_dir is not None:
        return args.state_dir
    env = os.environ.get("HEARTH_STATE_DIR")
    if env:
        return Path(env)
    return Path.home() / ".hearth"


def _repo(args: argparse.Namespace) -> Path:
    if args.repo is not None:
        return args.repo
    env = os.environ.get("HEARTH_REPO")
    if env:
        return Path(env)
    return Path.cwd()


def _open(args: argparse.Namespace) -> EvalQueue:
    state = _state_dir(args)
    db = args.db
    if db is None:
        env_db = os.environ.get("HEARTH_EVAL_QUEUE_DB")
        db = Path(env_db) if env_db else state / "eval-queue" / "queue.sqlite"
    results = args.results_dir
    if results is None:
        env_results = os.environ.get("HEARTH_EVAL_QUEUE_RESULTS")
        results = Path(env_results) if env_results else state / "eval-queue" / "results"
    logs = results.parent / "logs"
    return EvalQueue(db, results, logs)


def _job_dict(job: EvalJob) -> dict[str, object]:
    return {
        "id": job.id,
        "status": job.status,
        "git_ref": job.git_ref,
        "commit": job.commit_sha,
        "suite": job.suite,
        "model": job.model,
        "repeat": job.repeat_count,
        "pass_rate": job.pass_rate,
        "consistency": job.consistency,
        "result_path": job.result_path,
        "error": job.error,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


if __name__ == "__main__":
    raise SystemExit(main())
