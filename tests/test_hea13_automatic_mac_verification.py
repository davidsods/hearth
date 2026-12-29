"""Exercise the launchd command against a local main branch and an isolated Mac."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_main_update_runs_mac_verification_and_reports_test_bot_result(tmp_path: Path) -> None:
    home = tmp_path / "home"
    commands = home / "bin"
    commands.mkdir(parents=True)
    pool = home / "hearth-workers" / "rtpool" / "rtpool.py"
    pool.parent.mkdir(parents=True)
    pool.write_text(
        """import json
import os
import subprocess
import sys
from pathlib import Path

record = Path.home() / "smoke.json"
head = subprocess.check_output(
    ["git", "-C", os.environ["HEARTH_REPO"], "rev-parse", "HEAD"], text=True
).strip()
target = "mac-verify-" + head
if sys.argv[1:] == [
    "enqueue", "--source", "targeted", "--sha", head, "--suites", "smoke",
    "--models", "qwen4:35b-a3b", "--flags", "HEARTH_NB_EXPLICIT_WEB_SEARCH_ENABLED=0",
    "--target-id", target, "--kick",
]:
    record.write_text(json.dumps({"sha": head, "suite": "smoke"}))
elif sys.argv[1:] == ["wait", "--target", target, "--timeout", "900"]:
    assert json.loads(record.read_text())["sha"] == head
    print("123456789:synthetic_Telegram_token_123456789", file=sys.stderr)
    print(json.dumps({"target": {"sha": head, "status": "done"},
                      "results": {"smoke@qwen4:35b-a3b": os.environ["SMOKE_RESULT"]}}))
else:
    sys.exit("unexpected test pool command")
""",
        encoding="utf-8",
    )

    def command(name: str, body: str) -> Path:
        path = commands / name
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    command("uname", "echo Darwin\n")
    command("launchctl", 'echo "$*" >> "$HOME/launchctl.log"\nexit 1\n')
    python = command(
        "hearth-python",
        'if [ "$1" = "-c" ] && [[ "$2" == *queue_cli* ]]; then exit 1; fi\n'
        'if [ "$1" = "-m" ] && [ "$2" = "hearth_daemon.eval" ]; then\n'
        '  printf "eval %s\\n" "${3:-default}" >> "$HOME/evals.log"\n'
        '  echo "1/1 passed"\n'
        '  exit 0\n'
        'fi\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n',
    )
    source = tmp_path / "source"
    checkout = tmp_path / "checkout"
    state = home / "state"
    env = {
        "HOME": str(home),
        "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(home / "config"),
        "PATH": os.pathsep.join((str(commands), os.defpath)),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Hearth Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Hearth Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "HEARTH_REPO": str(checkout),
        "HEARTH_PYTHON": str(python),
        "HEARTH_STATE_DIR": str(state),
    }

    def git(*args: str, cwd: Path = tmp_path) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, env=env, capture_output=True, text=True,
            check=True, timeout=10,
        ).stdout.strip()

    git("init", "-b", "main", str(source))
    pool_repo = pool.parent.parent / "claude"
    git("init", "-b", "main", str(pool_repo))
    for relative in (
        "scripts/post-merge-verify.sh",
        "scripts/hearth-mac-verify.sh",
        "scripts/hearth-eval.sh",
        "scripts/lib/hearth-python.sh",
        "scripts/lib/install-receipt.sh",
    ):
        dest = source / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, dest)
    git("add", ".", cwd=source)
    git("commit", "-m", "Install the poller", cwd=source)
    git("clone", str(source), str(checkout))

    def poll(result: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(checkout / "scripts/post-merge-verify.sh")],
            cwd=checkout, env={**env, "SMOKE_RESULT": result},
            capture_output=True, text=True, timeout=20,
        )

    log = state / "post-merge-verify.log"
    for result in ("PASS", "FAIL"):
        git("commit", "--allow-empty", "-m", f"Merge {result}", cwd=source)
        head = git("rev-parse", "HEAD", cwd=source)
        run = poll(result)
        assert git("rev-parse", "HEAD", cwd=checkout) == head
        output = run.stdout + run.stderr
        assert "synthetic_Telegram_token" not in output
        assert "synthetic_Telegram_token" not in log.read_text()
        assert run.returncode == (0 if result == "PASS" else 50), output
        assert json.loads((home / "smoke.json").read_text()) == {"sha": head, "suite": "smoke"}
        assert git("cat-file", "-t", head, cwd=pool_repo) == "commit"
        if result == "FAIL":
            assert "Telegram test-bot smoke did not pass" in output
        assert not (home / "launchctl.log").exists()
        assert any(
            line.startswith(f"{result} ") and head in line for line in log.read_text().splitlines()
        )
    expected_evals = [
        "eval default", "eval --with-history-from-fixture",
        "eval default", "eval --with-history-from-fixture",
    ]
    assert (home / "evals.log").read_text().splitlines() == expected_evals
    assert poll("FAIL").returncode == 0
    assert any(
        line.startswith("UPTODATE ") and head in line for line in log.read_text().splitlines()
    )
    assert (home / "evals.log").read_text().splitlines() == expected_evals
