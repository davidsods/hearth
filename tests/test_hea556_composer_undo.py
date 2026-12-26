"""Exercise the native composer undo boundary with synthetic histories and no installed app."""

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
def test_hea556_composer_undo(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea556-mac-composer-undo.yaml").read_text())["cases"][0]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "composer-checks"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/ComposerUndoChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    subprocess.run([str(binary), str(tmp_path)], input=json.dumps({
        "title": case["inputs"]["prompt"], "other": case["metadata"]["other"],
        "reply": case["metadata"]["mock_reply"],
        "a": case["metadata"]["first_draft"], "b": case["metadata"]["second_draft"],
    }), text=True, check=True, timeout=20, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
