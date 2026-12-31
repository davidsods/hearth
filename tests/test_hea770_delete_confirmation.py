"""Drive the native Settings confirmation with an isolated reset target."""

import json
import subprocess

import pytest
import yaml

from test_hea506_mac_workspace import APP, ROOT, build_workspace, requires_swift


@requires_swift
@pytest.mark.timeout(225)  # Includes compiling the native workspace with a cold Swift cache.
def test_hea770_only_confirmed_and_authenticated_reset_reaches_handler(tmp_path):
    dataset = ROOT / "evals/features/hea770-mac-delete-all-data.yaml"
    metadata = yaml.safe_load(dataset.read_text())["cases"][0]["metadata"]
    fixture = tmp_path / "confirmation.json"
    fixture.write_text(json.dumps({
        "flag": metadata["flag"],
        "reply": metadata["mock_reply"],
        "invalidConfirmations": metadata["invalid_confirmations"],
    }))
    data = tmp_path / "synthetic-chat.txt"
    data.write_text(metadata["mock_reply"], encoding="utf-8")
    binary = tmp_path / "delete-confirmation"
    build_workspace(APP / "Verification/WorkspaceChecks.swift", binary, tmp_path / "modules")
    result = subprocess.run(
        [str(binary), "delete-confirmation", str(fixture), str(data)],
        cwd=tmp_path, capture_output=True, text=True, timeout=35, env={
            "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
        },
    )
    assert result.returncode == 0, result.stderr
    assert not data.exists()
