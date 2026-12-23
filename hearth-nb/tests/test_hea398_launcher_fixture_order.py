"""HEA-398: the OS-egress launcher checks research-fixture containment before starting or writing anything."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_WRAP = Path(__file__).resolve().parents[2] / "scripts" / "hearth-nb-os-egress-wrap.sh"


def test_containment_check_precedes_proxy_and_profile_in_the_script() -> None:
    text = _WRAP.read_text(encoding="utf-8")
    check = text.index("check_research_fixture_before_token_lookup")
    assert check < text.index("hearth_nb.egress_proxy serve")
    assert check < text.index("hearth_nb.os_egress write-profile")
    assert check < text.index("egress-permit-handoff.token")
    assert 'HEARTH_NB_RESEARCH_FIXTURE:-' in text[check - 200 : check]  # only when a fixture is configured


@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher requires macOS")
def test_failed_containment_check_starts_nothing(tmp_path: Path) -> None:
    log = tmp_path / "calls.log"
    stub = tmp_path / "python-stub"
    stub.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\ncase "$1" in -c) exit 1;; esac\nexit 0\n')
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    data = tmp_path / "data"
    data.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "HEARTH_NB_OS_EGRESS_ENFORCE": "1",
        "HEARTH_NB_OS_EGRESS_PYTHON": str(stub),
        "HEARTH_NB_RESEARCH_FIXTURE": str(tmp_path / "fixture.json"),
        "HEARTH_DATA_DIR": str(data),
    }
    done = subprocess.run([str(_WRAP), str(stub), "ignored"], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 1
    assert "containment check failed" in done.stderr
    calls = log.read_text()
    assert "egress_proxy" not in calls and "write-profile" not in calls
    assert not (data / "os-egress.sb").exists()
    assert not (data / "egress-permit-handoff.token").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher requires macOS")
def test_no_fixture_means_no_extra_check(tmp_path: Path) -> None:
    log = tmp_path / "calls.log"
    stub = tmp_path / "python-stub"
    stub.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\ncase "$1" in -c) exit 1;; esac\nexit 3\n')
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "HEARTH_NB_OS_EGRESS_ENFORCE": "1", "HEARTH_NB_OS_EGRESS_PYTHON": str(stub),
        "HEARTH_DATA_DIR": str(tmp_path),
    }
    subprocess.run([str(_WRAP), str(stub), "ignored"], env=env, capture_output=True, text=True, timeout=30)
    assert "research_fixture" not in log.read_text()
