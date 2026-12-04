"""Serialized Mac eval queue (HEA-84).

One job runs at a time. State is a SQLite file so a crashed worker can be
marked failed on the next start and the queue is still there after restart.

Cloud agents do not SSH to the Mac. They publish a JSON job onto the
``eval-inbox`` git branch. ``scripts/post-merge-verify.sh`` (the existing
HEA-13 launchd poll) fetches that ref and drains this table.

The worker invokes ``scripts/hearth-eval.sh`` only. It never passes
``--write-baseline-metrics``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

STATUSES = ("pending", "running", "finished", "failed")
INBOX_BRANCH = "eval-inbox"
INBOX_DIR = "eval-queue/inbox"
FORBIDDEN_EVAL_ARG = "--write-baseline-metrics"

_TOKEN_RE = re.compile(r"[0-9]{6,}:[A-Za-z0-9_-]{25,}")
_GITHUB_TOKEN_RE = re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")
_URL_USERINFO_RE = re.compile(r"([a-z][a-z0-9+.-]*://)[^/\s@]+@", re.IGNORECASE)
_SUMMARY_RE = re.compile(
    r"(?P<passed>\d+)/(?P<total>\d+) passed \((?P<pct>[\d.]+)%\)"
    r".*?model=(?P<model>'[^']*'|\"[^\"]*\"|\S+)"
    r".*?outcome_consistency=(?P<consistency>[\d.]+)%",
    re.DOTALL,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS eval_jobs (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    status TEXT NOT NULL,
    git_ref TEXT NOT NULL,
    commit_sha TEXT,
    suite TEXT NOT NULL,
    model TEXT NOT NULL,
    repeat_count INTEGER NOT NULL,
    result_path TEXT,
    error TEXT,
    exit_code INTEGER,
    pass_rate REAL,
    consistency REAL,
    worktree_path TEXT,
    log_path TEXT
);
CREATE TABLE IF NOT EXISTS worker_lock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    pid INTEGER NOT NULL,
    started_at TEXT NOT NULL
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def redact(text: str) -> str:
    """Strip credential-shaped substrings before anything is written to disk."""
    cleaned = _TOKEN_RE.sub("<REDACTED>", text)
    cleaned = _GITHUB_TOKEN_RE.sub("<REDACTED>", cleaned)
    cleaned = _URL_USERINFO_RE.sub(r"\1<REDACTED>@", cleaned)
    return cleaned


def validate_git_ref(git_ref: str) -> str:
    ref = git_ref.strip()
    if (
        not ref
        or ref.startswith("-")
        or any(ch in ref for ch in "\n\r\x00 \t^~:?*[]\\{}")
        or ".." in ref
    ):
        raise ValueError(f"invalid git ref: {git_ref!r}")
    return ref


def validate_model(model: str) -> str:
    name = model.strip()
    if not name or any(ch in name for ch in "\n\r\x00"):
        raise ValueError("invalid model name")
    return name


def validate_suite(suite: str) -> str:
    name = suite.strip()
    if not name or any(ch in name for ch in "\n\r\x00"):
        raise ValueError("invalid suite")
    if name == FORBIDDEN_EVAL_ARG or name.startswith(f"{FORBIDDEN_EVAL_ARG}="):
        raise ValueError("suite cannot request baseline writes")
    return name


def validate_repeat(repeat: int) -> int:
    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1:
        raise ValueError("repeat must be an integer >= 1")
    return repeat


def suite_to_args(suite: str) -> list[str]:
    key = validate_suite(suite)
    aliases = {
        "default": [],
        "default.yaml": [],
        "evals/default.yaml": [],
        "v2": ["--v2"],
        "v2.yaml": ["--v2"],
        "evals/v2.yaml": ["--v2"],
        "poisoned": ["--with-history-from-fixture"],
        "poisoned-history": ["--with-history-from-fixture"],
        "poisoned-history.yaml": ["--with-history-from-fixture"],
        "evals/poisoned-history.yaml": ["--with-history-from-fixture"],
    }
    if key in aliases:
        return list(aliases[key])
    if key.endswith((".yaml", ".yml")) or "/" in key:
        return ["--dataset", key]
    return ["--dataset", f"evals/{key}.yaml"]


def build_eval_command(script: Path, suite: str, repeat: int) -> list[str]:
    """Argv for the existing eval wrapper. Never includes baseline writes."""
    repeat = validate_repeat(repeat)
    command = [str(script), *suite_to_args(suite), "--repeat", str(repeat)]
    for part in command:
        if part == FORBIDDEN_EVAL_ARG or part.startswith(f"{FORBIDDEN_EVAL_ARG}="):
            raise RuntimeError("refusing to pass --write-baseline-metrics")
    return command


def parse_eval_summary(text: str) -> tuple[float | None, float | None]:
    """Return (pass_rate, consistency) from a hearth-eval summary line."""
    match = _SUMMARY_RE.search(text)
    if not match:
        return None, None
    passed = int(match.group("passed"))
    total = int(match.group("total"))
    pass_rate = (passed / total) if total else 0.0
    consistency = float(match.group("consistency")) / 100.0
    return pass_rate, consistency


def hearth_eval_is_running() -> bool:
    """True when another ``hearth-eval`` process is already running."""
    try:
        proc = subprocess.run(
            ["pgrep", "-f", "hearth-eval"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return False
    if proc.returncode != 0:
        return False
    me = os.getpid()
    for token in proc.stdout.split():
        try:
            pid = int(token)
        except ValueError:
            continue
        if pid != me:
            return True
    return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _git_identity_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Hearth eval queue")
    env.setdefault("GIT_AUTHOR_EMAIL", "eval-queue@hearth.local")
    env.setdefault("GIT_COMMITTER_NAME", env["GIT_AUTHOR_NAME"])
    env.setdefault("GIT_COMMITTER_EMAIL", env["GIT_AUTHOR_EMAIL"])
    return env


def resolve_commit(repo: Path, git_ref: str) -> str:
    ref = validate_git_ref(git_ref)
    local = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    if local.returncode == 0 and local.stdout.strip():
        return local.stdout.strip()
    fetched = _git(repo, "fetch", "--quiet", "origin", ref)
    if fetched.returncode != 0:
        detail = redact((fetched.stderr or fetched.stdout or "").strip())
        raise EvalQueueError(f"could not resolve git ref {ref!r}" + (f": {detail}" if detail else ""))
    resolved = _git(repo, "rev-parse", "--verify", "FETCH_HEAD")
    sha = resolved.stdout.strip()
    if resolved.returncode != 0 or not sha:
        raise EvalQueueError(f"could not resolve git ref {ref!r}")
    return sha


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


class EvalQueueError(Exception):
    pass


class EvalAlreadyRunning(EvalQueueError):
    """``pgrep -f hearth-eval`` matched; do not start a second eval."""


@dataclass
class EvalJob:
    id: str
    created_at: str
    started_at: str | None
    finished_at: str | None
    status: str
    git_ref: str
    commit_sha: str | None
    suite: str
    model: str
    repeat_count: int
    result_path: str | None
    error: str | None
    exit_code: int | None
    pass_rate: float | None
    consistency: float | None
    worktree_path: str | None = None
    log_path: str | None = None


@dataclass
class JobResult:
    commit: str
    model: str
    pass_rate: float | None
    consistency: float | None
    exit_code: int
    error: str | None = None
    log_path: str | None = None


@dataclass
class DrainResult:
    finished: int = 0
    failed: int = 0
    pending: int = 0
    running: int = 0
    locked: bool = False
    stopped_busy: bool = False
    imported: int = 0

    def line(self) -> str:
        extra = ""
        if self.locked:
            extra += " locked=1"
        if self.stopped_busy:
            extra += " busy=1"
        if self.imported:
            extra += f" imported={self.imported}"
        return (
            f"QUEUE finished={self.finished} failed={self.failed} "
            f"pending={self.pending} running={self.running}{extra}"
        )


def format_job_line(job: EvalJob) -> str:
    parts = [
        f"{job.status:<8}",
        job.id,
        f"ref={job.git_ref}",
        f"suite={job.suite}",
        f"model={job.model}",
        f"repeat={job.repeat_count}",
    ]
    if job.commit_sha:
        parts.append(f"commit={job.commit_sha}")
    if job.pass_rate is not None:
        parts.append(f"pass_rate={job.pass_rate:.3f}")
    if job.consistency is not None:
        parts.append(f"consistency={job.consistency:.3f}")
    if job.started_at:
        parts.append(f"started={job.started_at}")
    if job.finished_at:
        parts.append(f"finished={job.finished_at}")
    if job.result_path:
        parts.append(f"result={job.result_path}")
    if job.error:
        parts.append(f"error={job.error}")
    return "  ".join(parts)


def format_queue_report(jobs: list[EvalJob]) -> str:
    counts = {status: 0 for status in STATUSES}
    for job in jobs:
        counts[job.status] = counts.get(job.status, 0) + 1
    lines = [
        "pending={pending} running={running} finished={finished} failed={failed}".format(**counts)
    ]
    lines.extend(format_job_line(job) for job in jobs)
    return "\n".join(lines) + ("\n" if lines else "")


class EvalQueue:
    """FIFO eval jobs in one SQLite file. Callers run at most one job."""

    def __init__(self, db_path: Path, results_dir: Path, logs_dir: Path | None = None) -> None:
        self.db_path = db_path
        self.results_dir = results_dir
        self.logs_dir = logs_dir or results_dir.parent / "logs"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> EvalQueue:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def enqueue(
        self,
        *,
        git_ref: str,
        suite: str,
        model: str,
        repeat: int,
        job_id: str | None = None,
    ) -> tuple[EvalJob, bool]:
        ref = validate_git_ref(git_ref)
        suite_name = validate_suite(suite)
        model_name = validate_model(model)
        repeat_count = validate_repeat(int(repeat))
        identifier = job_id.strip() if job_id else str(uuid.uuid4())
        if not identifier or any(ch in identifier for ch in "/\n\r\x00"):
            raise ValueError("invalid job id")
        created_at = utcnow()
        try:
            self._conn.execute(
                """
                INSERT INTO eval_jobs (
                    id, created_at, status, git_ref, suite, model, repeat_count
                ) VALUES (?, ?, 'pending', ?, ?, ?, ?)
                """,
                (identifier, created_at, ref, suite_name, model_name, repeat_count),
            )
        except sqlite3.IntegrityError:
            existing = self.get(identifier)
            if existing is None:
                raise
            return existing, False
        job = self.get(identifier)
        if job is None:
            raise EvalQueueError(f"enqueue did not persist job {identifier}")
        return job, True

    def get(self, job_id: str) -> EvalJob | None:
        row = self._conn.execute("SELECT * FROM eval_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        return _job_from_row(row)

    def list_jobs(self) -> list[EvalJob]:
        rows = self._conn.execute(
            "SELECT * FROM eval_jobs ORDER BY created_at ASC, id ASC"
        ).fetchall()
        return [_job_from_row(row) for row in rows]

    def counts(self) -> dict[str, int]:
        counts = {status: 0 for status in STATUSES}
        for job in self.list_jobs():
            counts[job.status] = counts.get(job.status, 0) + 1
        return counts

    def claim_next(self) -> EvalJob | None:
        """Mark the oldest pending job running, unless one is already running."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            running = self._conn.execute(
                "SELECT id FROM eval_jobs WHERE status = 'running' LIMIT 1"
            ).fetchone()
            if running is not None:
                self._conn.execute("COMMIT")
                return None
            row = self._conn.execute(
                """
                SELECT id FROM eval_jobs
                WHERE status = 'pending'
                ORDER BY created_at ASC, id ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                self._conn.execute("COMMIT")
                return None
            started = utcnow()
            updated = self._conn.execute(
                """
                UPDATE eval_jobs
                SET status = 'running', started_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (started, row["id"]),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        if updated.rowcount != 1:
            return None
        return self.get(row["id"])

    def acquire_worker(self) -> bool:
        """Take the single-worker row. A live pid blocks a second worker."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute("SELECT pid FROM worker_lock WHERE id = 1").fetchone()
            if row is not None and _pid_alive(int(row["pid"])) and int(row["pid"]) != os.getpid():
                self._conn.execute("COMMIT")
                return False
            now = utcnow()
            self._conn.execute(
                """
                INSERT INTO worker_lock (id, pid, started_at) VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET pid = excluded.pid, started_at = excluded.started_at
                """,
                (os.getpid(), now),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return True

    def release_worker(self) -> None:
        self._conn.execute("DELETE FROM worker_lock WHERE id = 1 AND pid = ?", (os.getpid(),))

    def note_commit(self, job_id: str, commit: str) -> None:
        self._conn.execute(
            "UPDATE eval_jobs SET commit_sha = ? WHERE id = ?",
            (commit, job_id),
        )

    def note_worktree(self, job_id: str, path: str | None) -> None:
        self._conn.execute(
            "UPDATE eval_jobs SET worktree_path = ? WHERE id = ?",
            (path, job_id),
        )

    def release_to_pending(self, job_id: str) -> None:
        self._conn.execute(
            """
            UPDATE eval_jobs
            SET status = 'pending', started_at = NULL
            WHERE id = ? AND status = 'running'
            """,
            (job_id,),
        )

    def recover_orphaned_running(self, *, repo: Path | None = None) -> list[EvalJob]:
        """Mark jobs left ``running`` by a dead worker as failed, then continue."""
        rows = self._conn.execute(
            "SELECT * FROM eval_jobs WHERE status = 'running' ORDER BY created_at ASC, id ASC"
        ).fetchall()
        recovered: list[EvalJob] = []
        for row in rows:
            job = _job_from_row(row)
            self._cleanup_worktree(job, repo=repo)
            self._complete(
                job,
                status="failed",
                commit=job.commit_sha,
                pass_rate=None,
                consistency=None,
                exit_code=None,
                error="worker crashed before the job finished",
                log_path=job.log_path,
            )
            updated = self.get(job.id)
            if updated is not None:
                recovered.append(updated)
        return recovered

    def fail_job(self, job: EvalJob, error: str, *, exit_code: int | None = None) -> EvalJob:
        current = self.get(job.id) or job
        self._complete(
            current,
            status="failed",
            commit=current.commit_sha,
            pass_rate=None,
            consistency=None,
            exit_code=exit_code,
            error=redact(error)[:500],
            log_path=current.log_path,
        )
        updated = self.get(job.id)
        if updated is None:
            raise EvalQueueError(f"missing job {job.id}")
        return updated

    def finish_job(self, job: EvalJob, result: JobResult) -> EvalJob:
        current = self.get(job.id) or job
        status = "finished" if result.exit_code == 0 and not result.error else "failed"
        error = redact(result.error)[:500] if result.error else None
        if status == "failed" and error is None and result.exit_code not in (0, None):
            error = f"hearth-eval exited {result.exit_code}"
        commit = result.commit or current.commit_sha
        if commit:
            self.note_commit(job.id, commit)
        self._complete(
            current,
            status=status,
            commit=commit,
            pass_rate=result.pass_rate,
            consistency=result.consistency,
            exit_code=result.exit_code,
            error=error,
            log_path=result.log_path or current.log_path,
        )
        updated = self.get(job.id)
        if updated is None:
            raise EvalQueueError(f"missing job {job.id}")
        return updated

    def import_inboxes(self, *, repo: Path | None, ref: str, state_inbox: Path | None) -> int:
        imported = 0
        if state_inbox is not None and state_inbox.is_dir():
            for path in sorted(state_inbox.glob("*.json")):
                imported += self._import_json_text(path.read_text(encoding="utf-8"), source=str(path))
        if repo is not None and (repo / ".git").exists():
            imported += self._import_git_ref(repo, ref)
            imported += self._import_tracked_worktree(repo)
        return imported

    def drain(
        self,
        runner,
        *,
        already_running=None,
        repo: Path | None = None,
    ) -> DrainResult:
        """Run pending jobs strictly one after another.

        ``runner`` is called only while no other job is ``running``. Exceptions
        fail that job and the next one starts. ``EvalAlreadyRunning`` puts the
        claimed job back to pending and stops the drain.
        """
        if not self.acquire_worker():
            return self._drain_result(locked=True)
        try:
            self.recover_orphaned_running(repo=repo)
            busy = already_running or (lambda: False)
            while True:
                if busy():
                    return self._drain_result(stopped_busy=True)
                job = self.claim_next()
                if job is None:
                    return self._drain_result()
                try:
                    result = runner(job)
                except EvalAlreadyRunning:
                    self.release_to_pending(job.id)
                    return self._drain_result(stopped_busy=True)
                except Exception as exc:
                    self._cleanup_worktree(self.get(job.id) or job, repo=repo)
                    self.fail_job(job, f"{type(exc).__name__}: {exc}")
                    continue
                if not isinstance(result, JobResult):
                    self.fail_job(job, "runner returned no JobResult")
                    continue
                self.finish_job(job, result)
        finally:
            self.release_worker()

    def _import_json_text(self, text: str, *, source: str) -> int:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            print(f"QUEUE_SKIP invalid JSON in {source}")
            return 0
        if not isinstance(data, dict):
            print(f"QUEUE_SKIP inbox payload is not an object ({source})")
            return 0
        identifier = data.get("id")
        if not isinstance(identifier, str) or not identifier.strip():
            print(f"QUEUE_SKIP inbox job missing id ({source})")
            return 0
        try:
            repeat_raw = data.get("repeat", data.get("repeat_count"))
            repeat = validate_repeat(int(repeat_raw))
            _job, created = self.enqueue(
                git_ref=str(data["git_ref"]),
                suite=str(data["suite"]),
                model=str(data["model"]),
                repeat=repeat,
                job_id=identifier.strip(),
            )
        except (KeyError, TypeError, ValueError) as exc:
            print(f"QUEUE_SKIP {source}: {exc}")
            return 0
        return 1 if created else 0

    def _drain_result(self, *, locked: bool = False, stopped_busy: bool = False) -> DrainResult:
        counts = self.counts()
        return DrainResult(locked=locked, stopped_busy=stopped_busy, **counts)

    def _import_git_ref(self, repo: Path, ref: str) -> int:
        listed = _git(repo, "ls-tree", "-r", "--name-only", ref, INBOX_DIR)
        if listed.returncode != 0:
            return 0
        imported = 0
        for rel in listed.stdout.splitlines():
            if not rel.endswith(".json"):
                continue
            shown = _git(repo, "show", f"{ref}:{rel}")
            if shown.returncode != 0:
                continue
            imported += self._import_json_text(shown.stdout, source=f"{ref}:{rel}")
        return imported

    def _import_tracked_worktree(self, repo: Path) -> int:
        listed = _git(repo, "ls-files", "--", INBOX_DIR)
        if listed.returncode != 0:
            return 0
        imported = 0
        for rel in listed.stdout.splitlines():
            if not rel.endswith(".json"):
                continue
            path = repo / rel
            if not path.is_file():
                continue
            imported += self._import_json_text(path.read_text(encoding="utf-8"), source=rel)
        return imported

    def _complete(
        self,
        job: EvalJob,
        *,
        status: str,
        commit: str | None,
        pass_rate: float | None,
        consistency: float | None,
        exit_code: int | None,
        error: str | None,
        log_path: str | None,
    ) -> None:
        if status not in STATUSES:
            raise EvalQueueError(f"invalid status {status}")
        finished_at = utcnow()
        result_path = self.results_dir / f"{job.id}.json"
        payload = {
            "result_version": 1,
            "job_id": job.id,
            "status": status,
            "git_ref": job.git_ref,
            "commit": commit,
            "suite": job.suite,
            "model": job.model,
            "repeat": job.repeat_count,
            "pass_rate": pass_rate,
            "consistency": consistency,
            "exit_code": exit_code,
            "error": error,
            "started_at": job.started_at,
            "finished_at": finished_at,
            "log_path": log_path,
        }
        atomic_write_text(result_path, json.dumps(payload, indent=2) + "\n")
        self._conn.execute(
            """
            UPDATE eval_jobs
            SET status = ?, finished_at = ?, commit_sha = ?, result_path = ?,
                error = ?, exit_code = ?, pass_rate = ?, consistency = ?,
                log_path = ?, worktree_path = NULL
            WHERE id = ?
            """,
            (
                status,
                finished_at,
                commit,
                str(result_path),
                error,
                exit_code,
                pass_rate,
                consistency,
                log_path,
                job.id,
            ),
        )

    def _cleanup_worktree(self, job: EvalJob, *, repo: Path | None) -> None:
        path = job.worktree_path
        if not path:
            return
        if repo is not None and (repo / ".git").exists():
            _git(repo, "worktree", "remove", "--force", path)
        shutil.rmtree(path, ignore_errors=True)


def publish_inbox_job(
    repo: Path,
    payload: dict[str, object],
    *,
    remote: str = "origin",
    branch: str = INBOX_BRANCH,
) -> str:
    """Commit one inbox JSON onto ``remote/branch`` and push. No SSH."""
    if not isinstance(payload.get("id"), str):
        raise EvalQueueError("publish payload missing id")
    job_id = str(payload["id"])
    validate_git_ref(str(payload["git_ref"]))
    validate_suite(str(payload["suite"]))
    validate_model(str(payload["model"]))
    validate_repeat(int(payload["repeat"]))
    if remote.startswith("-") or branch.startswith("-"):
        raise EvalQueueError("invalid remote or branch")

    _git(repo, "fetch", "--quiet", remote, branch)
    remote_ref = f"{remote}/{branch}"
    has = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{remote_ref}^{{commit}}")
    parent = Path(tempfile.mkdtemp(prefix="hearth-eval-inbox-"))
    tmp = parent / "inbox"
    try:
        if has.returncode == 0 and has.stdout.strip():
            base = has.stdout.strip()
        else:
            base = _orphan_inbox_commit(repo)
        added = _git(repo, "worktree", "add", "--detach", str(tmp), base)
        if added.returncode != 0:
            raise EvalQueueError(redact(added.stderr or added.stdout or "worktree add failed")[:400])
        inbox = tmp / INBOX_DIR
        inbox.mkdir(parents=True, exist_ok=True)
        dest = inbox / f"{job_id}.json"
        dest.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        rel = dest.relative_to(tmp).as_posix()
        staged = _git(tmp, "add", "--", rel)
        if staged.returncode != 0:
            raise EvalQueueError(redact(staged.stderr or "git add failed")[:400])
        committed = subprocess.run(
            [
                "git",
                "-C",
                str(tmp),
                "-c",
                "user.email=eval-queue@hearth.local",
                "-c",
                "user.name=Hearth eval queue",
                "commit",
                "-m",
                f"eval queue job {job_id}",
            ],
            capture_output=True,
            text=True,
            check=False,
            env=_git_identity_env(),
        )
        if committed.returncode != 0:
            raise EvalQueueError(redact(committed.stderr or committed.stdout or "git commit failed")[:400])
        pushed = subprocess.run(
            ["git", "-C", str(tmp), "push", remote, f"HEAD:refs/heads/{branch}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if pushed.returncode != 0:
            raise EvalQueueError(
                "git push of eval-inbox failed: "
                + redact(pushed.stderr or pushed.stdout or "push failed")[:400]
            )
        _git(
            repo,
            "fetch",
            "--quiet",
            remote,
            f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
        )
        return f"{remote_ref}:{INBOX_DIR}/{job_id}.json"
    finally:
        _git(repo, "worktree", "remove", "--force", str(tmp))
        shutil.rmtree(parent, ignore_errors=True)


def _orphan_inbox_commit(repo: Path) -> str:
    empty = subprocess.run(
        ["git", "-C", str(repo), "mktree"],
        input=b"",
        capture_output=True,
        check=False,
    )
    if empty.returncode != 0 or not empty.stdout.strip():
        raise EvalQueueError(redact(empty.stderr.decode() if empty.stderr else "mktree failed")[:400])
    tree = empty.stdout.decode().strip()
    made = subprocess.run(
        ["git", "-C", str(repo), "commit-tree", tree, "-m", "eval inbox"],
        capture_output=True,
        check=False,
        env=_git_identity_env(),
    )
    if made.returncode != 0 or not made.stdout.strip():
        detail = made.stderr.decode() if made.stderr else "commit-tree failed"
        raise EvalQueueError(redact(detail)[:400])
    return made.stdout.decode().strip()


class HearthEvalRunner:
    """Run one job through ``scripts/hearth-eval.sh`` inside a detached worktree."""

    def __init__(
        self,
        *,
        repo: Path,
        script: Path | None = None,
        queue: EvalQueue | None = None,
        already_running=None,
        run=None,
    ) -> None:
        self.repo = repo
        self.script = script or (repo / "scripts" / "hearth-eval.sh")
        self.queue = queue
        self._already_running = already_running or hearth_eval_is_running
        self._run = run or subprocess.run

    def command_for(self, job: EvalJob) -> list[str]:
        return build_eval_command(self.script, job.suite, job.repeat_count)

    def __call__(self, job: EvalJob) -> JobResult:
        if self._already_running():
            raise EvalAlreadyRunning("pgrep -f hearth-eval matched; not starting another eval")
        if not self.script.is_file():
            raise EvalQueueError(f"missing eval script: {self.script}")
        sha = resolve_commit(self.repo, job.git_ref)
        if self.queue is not None:
            self.queue.note_commit(job.id, sha)
        parent: Path | None = None
        work: Path | None = None
        try:
            parent = Path(tempfile.mkdtemp(prefix=f"hearth-eval-queue-{job.id[:8]}-"))
            work = parent / "work"
            added = _git(self.repo, "worktree", "add", "--detach", str(work), sha)
            if added.returncode != 0:
                raise EvalQueueError(redact(added.stderr or "git worktree add failed")[:400])
            if self.queue is not None:
                self.queue.note_worktree(job.id, str(work))
            command = self.command_for(job)
            env = os.environ.copy()
            env["HEARTH_OLLAMA_MODEL"] = job.model
            proc = self._run(
                command,
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            log_path = None
            if self.queue is not None:
                log_file = self.queue.logs_dir / f"{job.id}.log"
                atomic_write_text(log_file, redact(stdout + ("\n" + stderr if stderr else "")))
                log_path = str(log_file)
            combined = stdout + "\n" + stderr
            pass_rate, consistency = parse_eval_summary(combined)
            error = None
            if proc.returncode != 0 and pass_rate is None:
                tail = redact(stderr or stdout).strip()
                error = f"hearth-eval exited {proc.returncode}" + (f": {tail[:300]}" if tail else "")
            return JobResult(
                commit=sha,
                model=job.model,
                pass_rate=pass_rate,
                consistency=consistency,
                exit_code=int(proc.returncode),
                error=error,
                log_path=log_path,
            )
        finally:
            if work is not None:
                _git(self.repo, "worktree", "remove", "--force", str(work))
            if parent is not None:
                shutil.rmtree(parent, ignore_errors=True)
            if self.queue is not None:
                self.queue.note_worktree(job.id, None)


def make_fake_runner(repo: Path | None, *, sleep_ms: int = 0):
    def runner(job: EvalJob) -> JobResult:
        if sleep_ms > 0:
            time.sleep(sleep_ms / 1000.0)
        if repo is not None and (repo / ".git").exists():
            commit = resolve_commit(repo, job.git_ref)
        else:
            commit = job.git_ref
        return JobResult(
            commit=commit,
            model=job.model,
            pass_rate=1.0,
            consistency=1.0,
            exit_code=0,
        )

    return runner


def make_crash_runner():
    def runner(job: EvalJob) -> JobResult:
        del job
        os._exit(99)

    return runner


def make_hold_runner(*, seconds: float, ready_file: Path | None):
    def runner(job: EvalJob) -> JobResult:
        if ready_file is not None:
            ready_file.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(ready_file, job.id + "\n")
        time.sleep(seconds)
        return JobResult(
            commit=job.commit_sha or job.git_ref,
            model=job.model,
            pass_rate=1.0,
            consistency=1.0,
            exit_code=0,
        )

    return runner


def _job_from_row(row: sqlite3.Row) -> EvalJob:
    keys = set(row.keys())
    return EvalJob(
        id=row["id"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        status=row["status"],
        git_ref=row["git_ref"],
        commit_sha=row["commit_sha"],
        suite=row["suite"],
        model=row["model"],
        repeat_count=int(row["repeat_count"]),
        result_path=row["result_path"],
        error=row["error"],
        exit_code=row["exit_code"],
        pass_rate=row["pass_rate"],
        consistency=row["consistency"],
        worktree_path=row["worktree_path"] if "worktree_path" in keys else None,
        log_path=row["log_path"] if "log_path" in keys else None,
    )
