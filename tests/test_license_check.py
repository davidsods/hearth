"""HEA-61 license-check.sh and policy enforcement."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
LICENSE_CHECK = REPO_ROOT / "scripts" / "license-check.sh"
POLICY = REPO_ROOT / "scripts" / "license_policy_check.py"
EXCEPTIONS = REPO_ROOT / "docs" / "license-exceptions.yml"
NOTICE_PACKAGING = REPO_ROOT / "scripts" / "ci-verify-notice-packaging.sh"
FAKE_GPL = REPO_ROOT / "tests" / "fixtures" / "hearth_ci_fake_gpl"


def _run(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path = REPO_ROOT) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **(env or {})}
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=merged,
        text=True,
        capture_output=True,
        timeout=600,
        check=False,
    )


def test_license_exceptions_file_has_reasons():
    data = yaml.safe_load(EXCEPTIONS.read_text(encoding="utf-8"))
    packages = data.get("packages") or {}
    for required in ("python-telegram-bot", "chardet", "sigstore-models", "dulwich"):
        assert required in packages
    chardet = packages["chardet"]
    chardet_reason = chardet if isinstance(chardet, str) else chardet.get("reason")
    assert chardet_reason == "transitive via nanobot-ai; no GPL/AGPL rule"
    for name, meta in packages.items():
        reason = meta if isinstance(meta, str) else meta.get("reason")
        assert reason and str(reason).strip(), f"{name} missing reason"


def test_license_policy_allows_multiline_mit_body():
    mit_body = "MIT License\n\nCopyright (c) Example\n\nPermission is hereby granted"
    payload = [{"Name": "example-mit", "Version": "1.0.0", "License": mit_body}]
    tmp_json = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(payload, tmp_json)
    tmp_json.close()
    proc = _run(
        [
            sys.executable,
            str(POLICY),
            "--exceptions",
            str(EXCEPTIONS),
            "--licenses-json",
            tmp_json.name,
        ]
    )
    Path(tmp_json.name).unlink(missing_ok=True)
    assert proc.returncode == 0, proc.stderr


def test_license_policy_blocks_gpl_json():
    payload = [
        {"Name": "hearth-ci-fake-gpl-dependency", "Version": "0.0.0", "License": "GPL-3.0-only"},
    ]
    tmp_json = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(payload, tmp_json)
    tmp_json.close()
    # Use the interpreter running pytest. `python3` on PATH may be system
    # Python without PyYAML, which exits before the GPL check (HEA-102).
    proc = _run(
        [
            sys.executable,
            str(POLICY),
            "--exceptions",
            str(EXCEPTIONS),
            "--licenses-json",
            tmp_json.name,
        ]
    )
    Path(tmp_json.name).unlink(missing_ok=True)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "GPL" in proc.stderr


@pytest.mark.timeout(630)  # installs the runtime tree into a fresh venv
def test_license_check_passes_runtime_tree():
    proc = _run(["bash", str(LICENSE_CHECK)], env={"HEARTH_LICENSE_CHECK_SKIP_INSTALL": ""})
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "License policy OK" in (proc.stdout + proc.stderr)




@pytest.mark.timeout(630)  # installs the runtime tree into a fresh venv
def test_license_check_blocks_fake_gpl_dependency():
    venv_dir = tempfile.mkdtemp()
    try:
        proc_venv = _run(["python3", "-m", "venv", venv_dir])
        assert proc_venv.returncode == 0, proc_venv.stderr
        py = Path(venv_dir) / "bin" / "python"
        pip = Path(venv_dir) / "bin" / "pip"
        for cmd in (
            [str(pip), "install", "-q", "pip-licenses", "-e", str(REPO_ROOT), "-e", str(FAKE_GPL)],
        ):
            install = _run(cmd)
            assert install.returncode == 0, install.stderr
        proc = _run(
            ["bash", str(LICENSE_CHECK)],
            env={
                "HEARTH_LICENSE_CHECK_PYTHON": str(py),
                "HEARTH_LICENSE_CHECK_SKIP_INSTALL": "1",
            },
        )
        assert proc.returncode == 1, proc.stdout
        assert "hearth-ci-fake-gpl-dependency" in proc.stderr
    finally:
        subprocess.run(["rm", "-rf", venv_dir], check=False)


def test_notice_packaging_inputs():
    proc = _run(["bash", str(NOTICE_PACKAGING)])
    assert proc.returncode == 0, proc.stderr or proc.stdout