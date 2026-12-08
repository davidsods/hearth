"""Upgrade cutover: doctor before classic removal and a stable live PID before cutover."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SYNC = REPO / "scripts/hearth-sync-nb-launch-agent.sh"


class _OllamaTagsHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        return

    def do_GET(self) -> None:
        if self.path != "/api/tags":
            self.send_response(404)
            self.end_headers()
            return
        body = b'{"models":[{"name":"test:latest"}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)


def _ollama_server() -> tuple[HTTPServer, threading.Thread, int]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = HTTPServer(("127.0.0.1", port), _OllamaTagsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, port


def _stub(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _install_nb_venv(home: Path) -> Path:
    src = REPO / ".venv-hearth-nb"
    if not (src / "bin/python").exists():
        raise RuntimeError("missing .venv-hearth-nb; run hearth-nb dev install first")
    sup = home / "Library/Application Support/Hearth"
    sup.mkdir(parents=True, exist_ok=True)
    dest = sup / "venv-nb"
    if dest.exists() or dest.is_symlink():
        if dest.is_symlink():
            dest.unlink()
        else:
            shutil.rmtree(dest)
    os.symlink(src, dest, target_is_directory=True)
    return dest / "bin/python"


def _write_doctor_env(home: Path, port: int) -> None:
    sup = home / "Library/Application Support/Hearth"
    sup.mkdir(parents=True, exist_ok=True)
    (sup / "data" / "nb").mkdir(parents=True, exist_ok=True)
    env = sup / ".env"
    env.write_text(
        "\n".join(
            [
                "HEARTH_OLLAMA_BASE_URL=http://127.0.0.1:"
                f"{port}/v1",
                "HEARTH_OLLAMA_MODEL=test:latest",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    hearth = home / ".hearth"
    hearth.mkdir(parents=True)
    token_file = hearth / "test-bot.env"
    token_file.write_text("HEARTH_TELEGRAM_BOT_TOKEN=0000000000:cutover-upgrade-test-not-real\n", encoding="utf-8")
    token_file.chmod(0o600)


def _launchctl_stub(
    state: Path,
    nb_bootstrap_exit: int,
    *,
    nb_short_lived: bool = False,
    ignore_nb_bootout: bool = False,
    ignore_legacy_bootout: bool = False,
    nb_unstable_stable: bool = False,
    legacy_bootstrap_duplicate: bool = False,
) -> str:
    dup_legacy = "1" if legacy_bootstrap_duplicate else "0"
    return f"""#!/bin/bash
set -euo pipefail
state="{state}"
log="{state}/calls.log"
echo "launchctl $*" >> "$log"
LABEL=""
PIDFILE=""
if [[ "$1" == "bootstrap" && "$3" == *com.hearth.nb.plist ]]; then
  if [[ {nb_bootstrap_exit} -ne 0 ]]; then
    exit {nb_bootstrap_exit}
  fi
  if [[ {'1' if nb_short_lived else '0'} -eq 1 ]]; then
    ( sleep 0.05 ) &
  else
    ( exec sleep 600 ) &
  fi
  echo $! > "$state/nb.pid"
  echo 1 > "$state/nb.runs"
  exit 0
fi
if [[ "$1" == "bootstrap" && "$3" == *com.hearth.daemon.plist ]]; then
  if [[ {dup_legacy} -eq 1 && -f "$state/legacy.pid" ]]; then
  pid="$(cat "$state/legacy.pid")"
  if kill -0 "$pid" 2>/dev/null; then
    echo "Bootstrap failed: 5: Input/output error" >&2
    exit 5
  fi
  fi
  ( exec sleep 600 ) &
  echo $! > "$state/legacy.pid"
  echo 1 > "$state/legacy.runs"
  exit 0
fi
if [[ "$1" == "print" ]]; then
  target="$2"
  if [[ "$target" == *com.hearth.nb ]]; then
    if [[ -f "$state/nb.pid" ]]; then
      pid="$(cat "$state/nb.pid")"
      if kill -0 "$pid" 2>/dev/null; then
        prints=0
        if [[ -f "$state/nb.prints" ]]; then
          prints="$(cat "$state/nb.prints")"
        fi
        prints=$((prints + 1))
        echo "${{prints}}" > "$state/nb.prints"
        runs="$(cat "$state/nb.runs")"
        if [[ {'1' if nb_unstable_stable else '0'} -eq 1 && "${{prints}}" -ge 3 ]]; then
          runs=99
        fi
        echo "pid = $pid"
        echo "runs = ${{runs}}"
        exit 0
      fi
    fi
    exit 1
  fi
  if [[ "$target" == *com.hearth.daemon ]]; then
    if [[ -f "$state/legacy.pid" ]]; then
      pid="$(cat "$state/legacy.pid")"
      if kill -0 "$pid" 2>/dev/null; then
        echo "pid = $pid"
        echo "runs = $(cat "$state/legacy.runs")"
        exit 0
      fi
    fi
    exit 1
  fi
fi
if [[ "$1" == "kickstart" ]]; then
  target="$2"
  if [[ "$target" == *com.hearth.daemon ]]; then
    ( exec sleep 600 ) &
    echo $! > "$state/legacy.pid"
    echo 1 > "$state/legacy.runs"
    exit 0
  fi
fi
if [[ "$1" == "bootout" ]]; then
  target="$2"
  if [[ "$target" == *com.hearth.nb ]]; then
    if [[ {'1' if ignore_nb_bootout else '0'} -eq 1 ]]; then
      exit 0
    fi
    if [[ -f "$state/nb.pid" ]]; then
      kill "$(cat "$state/nb.pid")" 2>/dev/null || true
      rm -f "$state/nb.pid"
    fi
    exit 0
  fi
  if [[ "$target" == *com.hearth.daemon ]]; then
    if [[ {'1' if ignore_legacy_bootout else '0'} -eq 1 ]]; then
      exit 0
    fi
    if [[ -f "$state/legacy.pid" ]]; then
      kill "$(cat "$state/legacy.pid")" 2>/dev/null || true
      rm -f "$state/legacy.pid"
    fi
    exit 0
  fi
fi
exit 0
"""


def _run_sync(
    tmp_path: Path,
    *,
    nb_bootstrap_exit: int = 0,
    nb_short_lived: bool = False,
    skip_doctor_env: bool = False,
    ignore_nb_bootout: bool = False,
    ignore_legacy_bootout: bool = False,
    nb_unstable_stable: bool = False,
    legacy_bootstrap_duplicate: bool = False,
    nb_preloaded: bool = False,
    legacy_zombie_before_doctor_fail: bool = False,
) -> subprocess.CompletedProcess[str]:
    server, _thread, port = _ollama_server()
    home = tmp_path / "home"
    home.mkdir()
    sup = home / "Library/Application Support/Hearth"
    existing = sup / "data" / "nb" / "hearth.db"
    existing.parent.mkdir(parents=True)
    existing.write_text("existing-nb-rows", encoding="utf-8")
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    legacy = agents / "com.hearth.daemon.plist"
    legacy.write_text("legacy-plist", encoding="utf-8")
    _install_nb_venv(home)
    if not skip_doctor_env:
        _write_doctor_env(home, port)
    state = tmp_path / "launchctl-state"
    state.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = state / "calls.log"
    _stub(bin_dir / "uname", "#!/bin/sh\necho Darwin\n")
    _stub(
        bin_dir / "launchctl",
        _launchctl_stub(
            state,
            nb_bootstrap_exit,
            nb_short_lived=nb_short_lived,
            ignore_nb_bootout=ignore_nb_bootout,
            ignore_legacy_bootout=ignore_legacy_bootout,
            nb_unstable_stable=nb_unstable_stable,
            legacy_bootstrap_duplicate=legacy_bootstrap_duplicate,
        ),
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
    env["HOME"] = str(home)
    env["HEARTH_SYNC_LAUNCH_AGENT_LOAD"] = "1"
    env["HEARTH_NB_STABLE_PID_SECONDS"] = "1"
    env.pop("HEARTH_OLLAMA_BASE_URL", None)
    env.pop("HEARTH_OLLAMA_MODEL", None)
    env.pop("HEARTH_LAUNCH_AGENT_LABEL", None)
    env.pop("HEARTH_DATA_DIR", None)
    env.pop("HEARTH_APP_SUPPORT", None)
    try:
        uid = os.getuid()
        if ignore_legacy_bootout or legacy_bootstrap_duplicate:
            subprocess.run(
                [
                    str(bin_dir / "launchctl"),
                    "bootstrap",
                    f"gui/{uid}",
                    str(legacy),
                ],
                check=True,
                env=env,
            )
        if nb_preloaded:
            nb_plist = agents / "com.hearth.nb.plist"
            nb_plist.write_text("nb-plist", encoding="utf-8")
            subprocess.run(
                [
                    str(bin_dir / "launchctl"),
                    "bootstrap",
                    f"gui/{uid}",
                    str(nb_plist),
                ],
                check=True,
                env=env,
            )
        if legacy_zombie_before_doctor_fail:
            subprocess.run(
                [
                    str(bin_dir / "launchctl"),
                    "bootstrap",
                    f"gui/{uid}",
                    str(legacy),
                ],
                check=True,
                env=env,
            )
            zombie_pid = int((state / "legacy.pid").read_text(encoding="utf-8").strip())
            os.kill(zombie_pid, signal.SIGKILL)
        proc = subprocess.run(
            ["bash", str(SYNC)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            timeout=120,
        )
    finally:
        server.shutdown()
    proc.calls_log = calls.read_text(encoding="utf-8") if calls.exists() else ""
    return proc


def test_doctor_passes_from_dotenv_without_process_ollama_env(tmp_path: Path) -> None:
    """Doctor must read Application Support .env; passing vars only in the process env hid the bug."""
    proc = _run_sync(tmp_path, skip_doctor_env=False)
    assert proc.returncode == 0, proc.stderr


def test_failed_health_check_leaves_the_legacy_daemon(tmp_path: Path) -> None:
    proc = _run_sync(tmp_path, skip_doctor_env=True)
    home = tmp_path / "home"
    legacy = home / "Library" / "LaunchAgents" / "com.hearth.daemon.plist"
    calls = proc.calls_log
    assert proc.returncode != 0
    assert "leaving com.hearth.daemon in place" in proc.stderr
    assert legacy.read_text(encoding="utf-8") == "legacy-plist"
    assert not any(
        "bootout" in line and "com.hearth.daemon" in line for line in calls.splitlines()
    )


def test_failed_doctor_boots_out_a_running_nb_job(tmp_path: Path) -> None:
    proc = _run_sync(tmp_path, skip_doctor_env=True, nb_preloaded=True)
    calls = proc.calls_log
    assert proc.returncode != 0
    assert "bootout" in calls and "com.hearth.nb" in calls


def test_failed_doctor_kickstarts_zombie_legacy(tmp_path: Path) -> None:
    proc = _run_sync(
        tmp_path,
        skip_doctor_env=True,
        legacy_zombie_before_doctor_fail=True,
    )
    calls = proc.calls_log
    assert proc.returncode != 0
    assert "kickstart" in calls and "com.hearth.daemon" in calls


def test_failed_doctor_refuses_legacy_when_nb_stays_registered(tmp_path: Path) -> None:
    proc = _run_sync(
        tmp_path,
        skip_doctor_env=True,
        nb_preloaded=True,
        ignore_nb_bootout=True,
    )
    home = tmp_path / "home"
    nb_plist = home / "Library" / "LaunchAgents" / "com.hearth.nb.plist"
    calls = proc.calls_log
    assert proc.returncode != 0
    assert "still registered after bootout" in proc.stderr
    assert "would run two engines" in proc.stderr
    assert nb_plist.exists()
    assert not any(
        "bootstrap" in line and "com.hearth.daemon" in line for line in calls.splitlines()
    )


def test_failed_nb_start_restores_the_legacy_daemon(tmp_path: Path) -> None:
    proc = _run_sync(tmp_path, nb_bootstrap_exit=1)
    home = tmp_path / "home"
    legacy = home / "Library" / "LaunchAgents" / "com.hearth.daemon.plist"
    calls = proc.calls_log
    assert proc.returncode != 0
    assert "restoring com.hearth.daemon" in proc.stderr
    assert legacy.read_text(encoding="utf-8") == "legacy-plist"
    assert "bootstrap" in calls
    assert str(legacy) in calls
    assert "com.hearth.daemon" in calls


def test_exited_nb_pid_restores_legacy_without_removing_classic_plist(tmp_path: Path) -> None:
    proc = _run_sync(tmp_path, nb_short_lived=True)
    home = tmp_path / "home"
    legacy = home / "Library/LaunchAgents" / "com.hearth.daemon.plist"
    assert proc.returncode != 0
    assert "restoring com.hearth.daemon" in proc.stderr
    assert legacy.exists()


def test_rollback_refuses_legacy_while_nb_still_registered(tmp_path: Path) -> None:
    proc = _run_sync(
        tmp_path,
        ignore_nb_bootout=True,
        nb_unstable_stable=True,
    )
    calls = proc.calls_log
    assert proc.returncode != 0
    assert "still registered after bootout" in proc.stderr
    assert "would run two engines" in proc.stderr
    assert not any(
        "bootstrap" in line and "com.hearth.daemon" in line for line in calls.splitlines()
    )


def test_success_path_fails_when_legacy_stays_registered(tmp_path: Path) -> None:
    proc = _run_sync(tmp_path, ignore_legacy_bootout=True)
    home = tmp_path / "home"
    legacy = home / "Library" / "LaunchAgents" / "com.hearth.daemon.plist"
    nb_plist = home / "Library" / "LaunchAgents" / "com.hearth.nb.plist"
    calls = proc.calls_log
    assert proc.returncode != 0
    assert "restoring com.hearth.daemon" in proc.stderr
    assert "still registered after bootout" in proc.stderr
    assert "would run two engines" in proc.stderr
    assert not nb_plist.exists()
    assert legacy.exists()
    assert "bootout" in calls and "com.hearth.nb" in calls


def test_healthy_nb_unloads_legacy_right_after_nb_bootstrap(tmp_path: Path) -> None:
    proc = _run_sync(tmp_path)
    home = tmp_path / "home"
    sup = home / "Library/Application Support/Hearth"
    legacy = home / "Library" / "LaunchAgents" / "com.hearth.daemon.plist"
    calls = proc.calls_log
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in calls.splitlines() if line.strip()]
    nb_boot_idx = next(
        i for i, line in enumerate(lines) if "bootstrap" in line and "com.hearth.nb" in line
    )
    legacy_bootout_idx = next(
        i for i, line in enumerate(lines) if "bootout" in line and "com.hearth.daemon" in line
    )
    assert nb_boot_idx < legacy_bootout_idx
    plist = (home / "Library" / "LaunchAgents" / "com.hearth.nb.plist").read_text(encoding="utf-8")
    data_dir = str(sup / "data")
    assert data_dir in plist
    assert "&lt;" not in plist or data_dir not in plist
    wrapper = (sup / "bin" / "hearth-nb-launch").read_text(encoding="utf-8")
    assert 'export HEARTH_DATA_DIR="${SUP}/data"' in wrapper
    assert "source " not in wrapper
    assert (sup / "data" / "nb" / "hearth.db").read_text(encoding="utf-8") == "existing-nb-rows"


def test_rollback_treats_already_running_legacy_as_success(tmp_path: Path) -> None:
    proc = _run_sync(
        tmp_path,
        nb_bootstrap_exit=1,
        legacy_bootstrap_duplicate=True,
    )
    home = tmp_path / "home"
    legacy = home / "Library" / "LaunchAgents" / "com.hearth.daemon.plist"
    assert proc.returncode != 0
    assert "restoring com.hearth.daemon" in proc.stderr
    assert "failed to bootstrap com.hearth.daemon during rollback" not in proc.stderr
    assert legacy.exists()