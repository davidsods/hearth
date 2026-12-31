"""Verify native chat copy actions with the HEA-774 synthetic feature cases."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_hea774_mac_draft_clipboard(tmp_path):
    dataset = ROOT / "evals/features/hea774-mac-copy-draft.yaml"
    cases = yaml.safe_load(dataset.read_text())["cases"]
    fixtures = [
        {
            "name": case["name"],
            "prompt": case["inputs"]["prompt"],
            "reply": case["metadata"]["mock_reply"],
            "label": case["metadata"]["copy_label"],
            "clipboard": case["metadata"]["expected_clipboard_text"],
            "retry": case["metadata"].get("retry", False),
        }
        for case in cases
    ]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "copy-draft"
    env = {"HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin"}
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/CopyDraftChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180, env=env)
    subprocess.run([str(binary), str(tmp_path)], input=json.dumps(fixtures),
                   text=True, check=True, timeout=30, env=env)
