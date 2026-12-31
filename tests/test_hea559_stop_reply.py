"""Exercise native pending messages and Stop with synthetic histories and no installed app."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_hea559_stop_reply(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea788-mac-pending-message-stop-default-on.yaml").read_text())["cases"][0]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "composer-checks"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/StopReplyChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    guards = tmp_path / "chat-guards"
    guard_phase = json.loads(subprocess.check_output([
        "plutil", "-extract", "objects.E10000000000000000000083", "json", "-o", "-",
        str(app / "Hearth.xcodeproj/project.pbxproj"),
    ], text=True))
    env = dict(os.environ, SCRIPT_OUTPUT_FILE_0=str(guards))
    for index, path in enumerate(guard_phase["inputPaths"]):
        env[f"SCRIPT_INPUT_FILE_{index}"] = path.replace("$(SRCROOT)", str(app))
    subprocess.run([guard_phase["shellPath"], "-c", guard_phase["shellScript"]], env=env, check=True, timeout=15)
    (guards / "hearth_nb/__init__.py").touch()
    subprocess.run([str(binary), str(tmp_path), sys.executable], input=json.dumps({
        "prompt": case["inputs"]["prompt"], "other": case["metadata"]["other"],
        "reply": case["metadata"]["mock_reply"],
    }), text=True, check=True, timeout=25, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
