"""Serialized eval queue (HEA-84). Linux CI uses a fake runner; no Ollama."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from hearth_daemon.cli import main as hearth_main
from hearth_daemon.eval.queue import (
    FORBIDDEN_EVAL_ARG,
    EvalAlreadyRunning,
    EvalQueue,
    HearthEvalRunner,
    build_eval_command,
    hearth_eval_is_running,
    make_fake_runner,
    parse_eval_summary,
)
from hearth_daemon.eval.queue_cli import main as queue_main

REPO_ROOT = Path(__file__).resolve().parents[1]
TOKEN_SHAPED = "123456789:AAHbotTokenSomethingLongEnoughxx"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_repo(path: Path, commits: int = 1) -> list[str]:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "ci@hearth.test"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "CI"], check=True)
    shas: list[str] = []
    for index in range(commits):
        (path / "README").write_text(f"v{index}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "README"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(path), "commit", "-m", f"v{index}"],
            check=True,
            capture_output=True,
        )
        shas.append(_git(path, "rev-parse", "HEAD"))
    return shas


def _queue(tmp_path: Path) -> EvalQueue:
    root = tmp_path / "state" / "eval-queue"
    return EvalQueue(root / "queue.sqlite", root / "results", root / "logs")


def _cli_env(tmp_path: Path, repo: Path) -> dict[str, str]:
    state = tmp_path / "state"
    return {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "HEARTH_REPO": str(repo),
        "HEARTH_STATE_DIR": str(state),
        "HEARTH_EVAL_QUEUE_DB": str(state / "eval-queue" / "queue.sqlite"),
        "HEARTH_EVAL_QUEUE_RESULTS": str(state / "eval-queue" / "results"),
    }


def _run_cli(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "hearth_daemon.eval.queue_cli", *args],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_build_eval_command_never_passes_write_baseline_metrics() -> None:
    script = Path("scripts/hearth-eval.sh")
    cases = {
        "default": [str(script), "--repeat", "3"],
        "v2": [str(script), "--v2", "--repeat", "3"],
        "poisoned-history": [str(script), "--with-history-from-fixture", "--repeat", "3"],
        "reliability-tools": [str(script), "--dataset", "evals/reliability-tools.yaml", "--repeat", "3"],
    }
    for suite, expected in cases.items():
        command = build_eval_command(script, suite, 3)
        assert command == expected
        assert FORBIDDEN_EVAL_ARG not in command
    with pytest.raises(ValueError):
        build_eval_command(script, FORBIDDEN_EVAL_ARG, 1)


def test_parse_eval_summary_reads_pass_rate_and_consistency() -> None:
    text = (
        "2/2 passed (100.0%) dataset='default' mode=full-agent model='llama3.2' "
        "repeat=1 seed=42 flaky=0 outcome_consistency=100.0% mean_tool_var=0.000"
    )
    assert parse_eval_summary(text) == (1.0, 1.0)
    partial = (
        "1/2 passed (50.0%) dataset='v2' mode=full-agent model='llama3.2' "
        "repeat=2 seed=42 flaky=1 outcome_consistency=50.0% mean_tool_var=0.500"
    )
    rate, consistency = parse_eval_summary(partial)
    assert rate == 0.5
    assert consistency == 0.5


def test_three_jobs_run_back_to_back_and_name_commit_and_model(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shas = _init_repo(repo, commits=3)
    models = ("llama3.2", "llama3.2-b", "llama3.2-c")
    events: list[tuple[str, str]] = []
    with _queue(tmp_path) as queue:
        for sha, model in zip(shas, models, strict=True):
            queue.enqueue(git_ref=sha, suite="default", model=model, repeat=1)

        def runner(job):
            other = EvalQueue(queue.db_path, queue.results_dir, queue.logs_dir)
            try:
                assert other.claim_next() is None
            finally:
                other.close()
            events.append(("start", job.id))
            time.sleep(0.03)
            events.append(("end", job.id))
            return make_fake_runner(repo)(job)

        queue.drain(runner, repo=repo)
        jobs = queue.list_jobs()

    assert [job.status for job in jobs] == ["finished", "finished", "finished"]
    assert [event[0] for event in events] == ["start", "end", "start", "end", "start", "end"]
    assert jobs[0].finished_at is not None and jobs[1].started_at is not None
    assert jobs[0].finished_at <= jobs[1].started_at
    assert jobs[1].finished_at is not None and jobs[2].started_at is not None
    assert jobs[1].finished_at <= jobs[2].started_at
    for job, sha, model in zip(jobs, shas, models, strict=True):
        assert job.commit_sha == sha
        assert job.model == model
        assert job.result_path is not None
        payload = json.loads(Path(job.result_path).read_text(encoding="utf-8"))
        assert payload["commit"] == sha
        assert payload["model"] == model
        assert payload["pass_rate"] == 1.0
        assert payload["consistency"] == 1.0
        assert payload["status"] == "finished"


def test_runner_exception_marks_failed_and_starts_the_next(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)[0]
    with _queue(tmp_path) as queue:
        first, _ = queue.enqueue(git_ref=sha, suite="default", model="llama3.2", repeat=1, job_id="first")
        second, _ = queue.enqueue(git_ref=sha, suite="v2", model="llama3.2", repeat=1, job_id="second")

        def runner(job):
            if job.id == first.id:
                raise RuntimeError(f"boom {TOKEN_SHAPED}")
            return make_fake_runner(repo)(job)

        queue.drain(runner, repo=repo)
        failed = queue.get(first.id)
        finished = queue.get(second.id)
        assert failed is not None and failed.status == "failed"
        assert finished is not None and finished.status == "finished"
        assert finished.commit_sha == sha
        assert finished.model == "llama3.2"
        failed_body = Path(failed.result_path or "").read_text(encoding="utf-8")
        assert TOKEN_SHAPED not in failed_body
        assert "<REDACTED>" in failed_body
        finished_body = json.loads(Path(finished.result_path or "").read_text(encoding="utf-8"))
        assert finished_body["commit"] == sha
        assert finished_body["model"] == "llama3.2"


def test_queue_survives_close_and_reopen(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)[0]
    db = tmp_path / "state" / "eval-queue" / "queue.sqlite"
    results = tmp_path / "state" / "eval-queue" / "results"
    logs = tmp_path / "state" / "eval-queue" / "logs"
    with EvalQueue(db, results, logs) as queue:
        queue.enqueue(git_ref=sha, suite="default", model="llama3.2", repeat=2, job_id="keep")
    with EvalQueue(db, results, logs) as reopened:
        jobs = reopened.list_jobs()
        assert len(jobs) == 1
        assert jobs[0].id == "keep"
        assert jobs[0].status == "pending"
        assert jobs[0].model == "llama3.2"
        assert jobs[0].repeat_count == 2
        assert jobs[0].git_ref == sha


def test_crashed_process_is_failed_and_next_job_starts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)[0]
    env = _cli_env(tmp_path, repo)
    assert _run_cli(
        ["enqueue", "--git-ref", sha, "--suite", "default", "--model", "llama3.2", "--repeat", "1", "--id", "crash-me"],
        env,
    ).returncode == 0
    assert _run_cli(
        ["enqueue", "--git-ref", sha, "--suite", "v2", "--model", "model-next", "--repeat", "1", "--id", "after-crash"],
        env,
    ).returncode == 0
    crashed = _run_cli(["work", "--runner", "crash"], env)
    assert crashed.returncode == 99
    # The crashed process is gone. A new process is the restart.
    listed = _run_cli(["queue"], env)
    assert listed.returncode == 0
    assert "crash-me" in listed.stdout
    assert "running" in listed.stdout
    resumed = _run_cli(["work", "--runner", "fake"], env)
    assert resumed.returncode == 0, resumed.stderr
    report = _run_cli(["queue"], env).stdout
    assert "failed" in report
    assert "finished" in report
    failed = json.loads((tmp_path / "state" / "eval-queue" / "results" / "crash-me.json").read_text())
    finished = json.loads((tmp_path / "state" / "eval-queue" / "results" / "after-crash.json").read_text())
    assert failed["status"] == "failed"
    assert "crashed" in (failed["error"] or "")
    assert failed["model"] == "llama3.2"
    assert finished["status"] == "finished"
    assert finished["commit"] == sha
    assert finished["model"] == "model-next"


def test_killed_worker_leaves_the_queue_intact_and_next_run_recovers(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)[0]
    env = _cli_env(tmp_path, repo)
    state = tmp_path / "state"
    assert _run_cli(
        ["enqueue", "--git-ref", "HEAD", "--suite", "default", "--model", "llama3.2", "--repeat", "1", "--id", "held"],
        env,
    ).returncode == 0
    assert _run_cli(
        ["enqueue", "--git-ref", "HEAD", "--suite", "default", "--model", "llama3.2", "--repeat", "1", "--id", "waiting"],
        env,
    ).returncode == 0
    ready = state / "hold-ready"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "hearth_daemon.eval.queue_cli",
            "work",
            "--runner",
            "hold",
            "--hold-seconds",
            "60",
            "--ready-file",
            str(ready),
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 15
        while time.time() < deadline and not ready.is_file():
            if proc.poll() is not None:
                out, err = proc.communicate()
                raise AssertionError(f"holder exited early {proc.returncode}: {out} {err}")
            time.sleep(0.05)
        assert ready.is_file(), "hold runner did not claim a job"
        blocked = _run_cli(["work", "--runner", "fake"], env)
        assert blocked.returncode == 0, blocked.stderr
        assert "locked=1" in blocked.stdout
        waiting = json.loads(
            _run_cli(["queue", "--json"], env).stdout
        )
        by_id = {row["id"]: row for row in waiting}
        assert by_id["held"]["status"] == "running"
        assert by_id["waiting"]["status"] == "pending"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    recovered = _run_cli(["work", "--runner", "fake"], env)
    assert recovered.returncode == 0, recovered.stderr
    rows = {row["id"]: row for row in json.loads(_run_cli(["queue", "--json"], env).stdout)}
    assert rows["held"]["status"] == "failed"
    assert rows["waiting"]["status"] == "finished"
    assert rows["waiting"]["commit"] == sha
    assert rows["waiting"]["model"] == "llama3.2"
    assert rows["held"]["model"] == "llama3.2"


def test_real_runner_uses_hearth_eval_script_and_records_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)[0]
    args_file = tmp_path / "args.txt"
    model_file = tmp_path / "model.txt"
    script = tmp_path / "hearth-eval.sh"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            printf '%s\\n' "$@" > "{args_file}"
            printf '%s\\n' "$HEARTH_OLLAMA_MODEL" > "{model_file}"
            echo "1/1 passed (100.0%) dataset='default' mode=full-agent model='llama3.2' repeat=1 seed=42 flaky=0 outcome_consistency=100.0% mean_tool_var=0.000"
            exit 0
            """
        ),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    with _queue(tmp_path) as queue:
        job, _ = queue.enqueue(git_ref="HEAD", suite="v2", model="llama3.2", repeat=2, job_id="real-1")
        runner = HearthEvalRunner(repo=repo, script=script, queue=queue, already_running=lambda: False)
        queue.drain(runner, repo=repo, already_running=lambda: False)
        done = queue.get(job.id)
        assert done is not None
        assert done.status == "finished"
        assert done.commit_sha == sha
        payload = json.loads(Path(done.result_path or "").read_text(encoding="utf-8"))
        assert payload["commit"] == sha
        assert payload["model"] == "llama3.2"
        assert payload["pass_rate"] == 1.0
        assert payload["consistency"] == 1.0
    recorded = args_file.read_text(encoding="utf-8").splitlines()
    assert recorded == ["--v2", "--repeat", "2"]
    assert FORBIDDEN_EVAL_ARG not in recorded
    assert model_file.read_text(encoding="utf-8").strip() == "llama3.2"


def test_pgrep_match_does_not_start_another_eval(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    sleeper = subprocess.Popen(
        ["bash", "-c", "exec -a hearth-eval sleep 60"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert hearth_eval_is_running()
        with _queue(tmp_path) as queue:
            queue.enqueue(git_ref="HEAD", suite="default", model="llama3.2", repeat=1, job_id="blocked")
            script = tmp_path / "hearth-eval.sh"
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
            runner = HearthEvalRunner(repo=repo, script=script, queue=queue)
            with pytest.raises(EvalAlreadyRunning):
                runner(queue.get("blocked"))  # type: ignore[arg-type]
            result = queue.drain(runner, repo=repo)
            assert result.stopped_busy
            assert queue.get("blocked").status == "pending"  # type: ignore[union-attr]
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
        sleeper.wait(timeout=10)


def test_publish_to_eval_inbox_is_imported_without_ssh(tmp_path: Path) -> None:
    bare = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    shas = _init_repo(repo)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)
    env = _cli_env(tmp_path, repo)
    published = _run_cli(
        [
            "enqueue",
            "--git-ref",
            shas[0],
            "--suite",
            "default",
            "--model",
            "llama3.2",
            "--repeat",
            "1",
            "--id",
            "from-inbox",
            "--publish",
        ],
        env,
    )
    assert published.returncode == 0, published.stderr
    assert "eval-inbox" in published.stdout
    assert "ssh" not in published.stdout.lower()
    drained = _run_cli(["work", "--import-inbox", "--runner", "fake"], env)
    assert drained.returncode == 0, drained.stderr
    assert "finished=1" in drained.stdout
    payload = json.loads((tmp_path / "state" / "eval-queue" / "results" / "from-inbox.json").read_text())
    assert payload["commit"] == shas[0]
    assert payload["model"] == "llama3.2"
    again = _run_cli(["work", "--import-inbox", "--runner", "fake"], env)
    assert again.returncode == 0, again.stderr
    assert "finished=1" in again.stdout
    assert "pending=0" in again.stdout


def test_hearth_eval_queue_lists_statuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    sha = _init_repo(repo)[0]
    state = tmp_path / "state"
    code = queue_main(
        [
            "enqueue",
            "--git-ref",
            sha,
            "--suite",
            "default",
            "--model",
            "llama3.2",
            "--repeat",
            "1",
            "--id",
            "listed",
            "--state-dir",
            str(state),
            "--repo",
            str(repo),
        ]
    )
    assert code == 0
    listed = queue_main(["queue", "--state-dir", str(state)])
    assert listed == 0
    text = capsys.readouterr().out
    assert "pending=1" in text
    assert "listed" in text
    assert "llama3.2" in text
    with pytest.raises(SystemExit) as raised:
        hearth_main(["eval", "queue", "--state-dir", str(state)])
    assert raised.value.code == 0
