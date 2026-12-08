"""Bundled daemon layout and install script defaults (HEA-30)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_install_script_default_bundled_mode():
    text = (REPO / "scripts/install-dev.sh").read_text(encoding="utf-8")
    assert 'HEARTH_INSTALL_MODE="${HEARTH_INSTALL_MODE:-bundled}"' in text
    assert "download_release_zip_public" in text
    assert "bundled_download_failed_die" in text
    assert "run_mac_preflight" in text
    assert "hearth-daemon-preflight" in text


def test_default_install_output_avoids_gh_auth():
    text = (REPO / "scripts/install-dev.sh").read_text(encoding="utf-8")
    bundled_block = text.split('if [[ "${HEARTH_INSTALL_MODE}" == "bundled" ]]; then')[1].split("return 0")[0]
    lower = bundled_block.lower()
    assert "gh auth login" not in lower
    assert "github_token" not in lower
    assert "private repo" not in lower


@pytest.mark.timeout(330)  # builds wheels and a venv
def test_ci_bundled_smoke_script():
    proc = subprocess.run(
        ["bash", str(REPO / "scripts/ci-bundled-daemon-smoke.sh")],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "bundled daemon smoke OK" in proc.stdout
    assert "gh " not in (REPO / "scripts/hearth-daemon-bootstrap-bundled.sh").read_text()


@pytest.mark.timeout(600)
def test_ci_bundled_nb_smoke_script():
    proc = subprocess.run(
        ["bash", str(REPO / "scripts/ci-bundled-nb-smoke.sh")],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=540,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "bundled hearth-nb smoke OK" in proc.stdout


def test_daemon_layout_valid_for_bundle(tmp_path):
    from hearth_daemon.install_state import bundled_layout_valid, daemon_layout_valid

    bundle = tmp_path / "hearth-daemon"
    (bundle / "wheels").mkdir(parents=True)
    (bundle / "manifest.json").write_text("{}", encoding="utf-8")
    assert bundled_layout_valid(bundle)
    assert daemon_layout_valid(bundle)