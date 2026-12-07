"""Upgrade cutover: keep the existing data dir, and do not drop the classic daemon early."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SYNC = REPO / "scripts/hearth-sync-nb-launch-agent.sh"


def _stub(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _run_sync(tmp_path: Path, *, doctor_exit: int, nb_bootstrap_exit: int) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "home"
    sup = home / "Library" / "Application Support" / "Hearth"
    existing = sup / "data" / "nb" / "hearth.db"
    existing.parent.mkdir(parents=True)
    existing.write_text("existing-nb-rows", encoding="utf-8")
    (sup / "venv-nb" / "bin").mkdir(parents=True)
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    legacy = agents / "com.hearth.daemon.plist"
    legacy.write_text("legacy-plist", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    _stub(
        bin_dir / "uname",
        "#!/bin/sh\necho Darwin\n",
    )
    _stub(
        bin_dir / "launchctl",
        f"""#!/bin/bash
echo "launchctl $*" >> "{calls}"
if [[ "$1" == "bootstrap" && "$3" == *com.hearth.nb.plist ]]; then
  exit {nb_bootstrap_exit}
fi
exit 0
""",
    )
    _stub(
        sup / "venv-nb" / "bin" / "python",
        f"""#!/bin/bash
if [[ "$1" == "-m" && "$2" == "hearth_nb" && "$3" == "doctor" ]]; then
  echo "doctor" >> "{calls}"
  exit {doctor_exit}
fi
echo "python $*" >> "{calls}"
exit 0
""",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
    env["HOME"] = str(home)
    env["HEARTH_SYNC_LAUNCH_AGENT_LOAD"] = "1"
    env.pop("HEARTH_APP_SUPPORT", None)
    return subprocess.run(
        ["bash", str(SYNC)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def test_failed_health_check_leaves_the_legacy_daemon(tmp_path: Path) -> None:
    proc = _run_sync(tmp_path, doctor_exit=1, nb_bootstrap_exit=0)
    home = tmp_path / "home"
    legacy = home / "Library" / "LaunchAgents" / "com.hearth.daemon.plist"
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert proc.returncode != 0
    assert "leaving com.hearth.daemon in place" in proc.stderr
    assert legacy.read_text(encoding="utf-8") == "legacy-plist"
    assert "bootout" not in calls
    assert "doctor" in calls
    nested = home / "Library" / "Application Support" / "Hearth" / "data" / "nb" / "nb"
    assert not nested.exists()


def test_failed_nb_start_restores_the_legacy_daemon(tmp_path: Path) -> None:
    proc = _run_sync(tmp_path, doctor_exit=0, nb_bootstrap_exit=1)
    home = tmp_path / "home"
    legacy = home / "Library" / "LaunchAgents" / "com.hearth.daemon.plist"
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert proc.returncode != 0
    assert "restoring com.hearth.daemon" in proc.stderr
    assert legacy.read_text(encoding="utf-8") == "legacy-plist"
    assert calls.index("doctor") < calls.index("bootout")
    assert "bootstrap" in calls
    legacy_boot = f"bootstrap gui/"
    assert legacy_boot in calls
    assert str(legacy) in calls
    existing = home / "Library" / "Application Support" / "Hearth" / "data" / "nb" / "hearth.db"
    assert existing.read_text(encoding="utf-8") == "existing-nb-rows"
    assert not (existing.parent / "nb").exists()


def test_healthy_nb_keeps_the_existing_data_dir_then_removes_legacy(tmp_path: Path) -> None:
    proc = _run_sync(tmp_path, doctor_exit=0, nb_bootstrap_exit=0)
    home = tmp_path / "home"
    sup = home / "Library" / "Application Support" / "Hearth"
    legacy = home / "Library" / "LaunchAgents" / "com.hearth.daemon.plist"
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    assert calls.index("doctor") < calls.index("bootout")
    assert not legacy.exists()
    plist = (home / "Library" / "LaunchAgents" / "com.hearth.nb.plist").read_text(encoding="utf-8")
    data_dir = str(sup / "data")
    assert data_dir in plist
    assert f"{data_dir}/nb" not in plist
    wrapper = (sup / "bin" / "hearth-nb-launch").read_text(encoding="utf-8")
    assert 'export HEARTH_DATA_DIR="${SUP}/data"' in wrapper
    assert "source " not in wrapper
    assert (sup / "data" / "nb" / "hearth.db").read_text(encoding="utf-8") == "existing-nb-rows"
    assert not (sup / "data" / "nb" / "nb").exists()
