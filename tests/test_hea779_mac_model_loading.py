"""Verify Mac chat loading and recovery through the Swift workspace send path."""

import json
import os
import subprocess
import sys

import pytest
import yaml

from test_hea506_mac_workspace import ROOT, requires_swift, workspace_guards, workspace_host


@requires_swift
@pytest.mark.timeout(225)  # Allow a cold Swift workspace build.
def test_model_loading_status_tracks_the_sending_chat_and_preserves_failed_drafts(workspace_host, tmp_path):
    _, binary, guards = workspace_host
    dataset = ROOT / "evals/features/hea779-mac-model-loading-status.yaml"
    fixture = tmp_path / "cases.json"
    fixture.write_text(json.dumps([
        {
            "state": case["metadata"]["model_state"],
            "prompt": case["inputs"]["prompt"],
            "reply": case["metadata"]["mock_reply"],
        }
        for case in yaml.safe_load(dataset.read_text())["cases"]
    ]))
    subprocess.run(
        [str(binary), "model-loading", str(fixture), str(tmp_path / "profile"), str(guards), sys.executable],
        check=True, timeout=30,
        env=dict(os.environ, HOME=str(tmp_path), CFFIXED_USER_HOME=str(tmp_path),
                 TMPDIR=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path)),
    )
