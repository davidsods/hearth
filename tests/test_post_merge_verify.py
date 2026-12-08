"""post-merge-verify.sh no-op and dirty-tree behavior (Ubuntu CI)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "post-merge-verify.sh"


def _run(
    *,
    repo: Path,
    state_dir: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged = {
        **os.environ,
        "HEARTH_REPO": str(repo),
        "HEARTH_STATE_DIR": str(state_dir),
        **(env or {}),
    }
    return subprocess.run(
        ["bash", str(SCRIPT)],
        text=True,
        cwd=REPO_ROOT,
        env=merged,
        capture_output=True,
        timeout=120,
        check=False,
    )


def _init_tracked_clone(tmp_path: Path) -> tuple[Path, Path]:
    """Bare origin plus working clone with one commit on main."""
    bare = tmp_path / "origin.git"
    work = tmp_path / "hearth"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    work.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=work, check=True, capture_output=True)
    (work / "README").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "README"], cwd=work, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=ci@hearth.test", "-c", "user.name=CI", "commit", "-m", "v1"],
        cwd=work,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=work, check=True, capture_output=True)
    return bare, work


def test_post_merge_verify_noop_when_already_at_origin_main(tmp_path: Path) -> None:
    _, work = _init_tracked_clone(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    log = state / "post-merge-verify.log"
    proc = _run(repo=work, state_dir=state)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    text = log.read_text(encoding="utf-8")
    assert "UPTODATE" in text
    assert "verify_exit=" not in text


def test_post_merge_verify_ignores_installer_marker_untracked(tmp_path: Path) -> None:
    _, work = _init_tracked_clone(tmp_path)
    (work / ".hearth-installer-managed").write_text("managed\n", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    proc = _run(repo=work, state_dir=state)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    log = state / "post-merge-verify.log"
    assert not log.exists() or "DIRTY" not in log.read_text(encoding="utf-8")


def test_post_merge_verify_still_dirty_with_marker_plus_other_change(tmp_path: Path) -> None:
    _, work = _init_tracked_clone(tmp_path)
    (work / ".hearth-installer-managed").write_text("managed\n", encoding="utf-8")
    (work / "other-untracked.txt").write_text("dirty\n", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    proc = _run(repo=work, state_dir=state)
    assert proc.returncode == 2, proc.stderr or proc.stdout
    log = (state / "post-merge-verify.log").read_text(encoding="utf-8")
    assert "DIRTY" in log


def test_post_merge_verify_stops_on_dirty_tree(tmp_path: Path) -> None:
    _, work = _init_tracked_clone(tmp_path)
    (work / "local-only.txt").write_text("dirty\n", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    proc = _run(repo=work, state_dir=state)
    assert proc.returncode == 2, proc.stderr or proc.stdout
    log = (state / "post-merge-verify.log").read_text(encoding="utf-8")
    assert "DIRTY" in log
    assert "local changes" in log


def test_post_merge_verify_imports_inbox_and_drains_with_fake_runner(tmp_path: Path) -> None:
    _, work = _init_tracked_clone(tmp_path)
    sha = subprocess.check_output(
        ["git", "-C", str(work), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    state = tmp_path / "state"
    inbox = state / "eval-queue" / "inbox"
    inbox.mkdir(parents=True)
    job_id = "job-inbox-1"
    (inbox / f"{job_id}.json").write_text(
        json.dumps(
            {
                "id": job_id,
                "git_ref": "HEAD",
                "suite": "default",
                "model": "llama3.2",
                "repeat": 1,
            }
        ),
        encoding="utf-8",
    )
    proc = _run(
        repo=work,
        state_dir=state,
        env={
            "PYTHONPATH": ":".join(
                [
                    str(REPO_ROOT / "src"),
                    str(REPO_ROOT / "hearth-nb-dev" / "src"),
                ]
            ),
            "HEARTH_EVAL_QUEUE_RUNNER": "fake",
        },
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    log = (state / "post-merge-verify.log").read_text(encoding="utf-8")
    assert "UPTODATE" in log
    assert "finished=1" in log
    result = json.loads((state / "eval-queue" / "results" / f"{job_id}.json").read_text(encoding="utf-8"))
    assert result["commit"] == sha
    assert result["model"] == "llama3.2"
    assert result["status"] == "finished"
    assert "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in json.dumps(result)


def test_post_merge_verify_script_present() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash")
    assert "git pull --ff-only" in text
    assert "git reset --hard" not in text
    assert ".env" not in text or "Never reads or writes .env" in text
    assert "HEARTH_INSTALLER_MARKER" in text
    assert "repo_has_blocking_local_changes" in text
    assert "hearth_daemon.eval.queue_cli" in text
    assert "eval-inbox" in text
    assert "--write-baseline-metrics" not in text
    assert "ssh " not in text