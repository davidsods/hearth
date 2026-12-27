"""Exercise the native transcript during window resizing with synthetic histories and no installed app."""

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
def test_hea564_transcript_resize(tmp_path):
    run_transcript(tmp_path, "hea564-transcript-resize")


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_hea569_chat_search(tmp_path):
    run_transcript(tmp_path, "hea569-mac-chat-search", "--search")


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_hea595_transcript_follow(tmp_path):
    run_transcript(tmp_path, "hea595-transcript-follow", "--follow")


def run_transcript(tmp_path, name, *args):
    case = yaml.safe_load((ROOT / f"evals/features/{name}.yaml").read_text())["cases"][0]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "transcript-resize"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/TranscriptResizeChecks.swift"),
        str(app / "Verification/ChatSearchChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    subprocess.run([str(binary), str(tmp_path), str(ROOT / "hearth-nb/src"), sys.executable, *args], input=json.dumps({
        "prompt": case["inputs"]["prompt"],
        "reply": case["metadata"]["mock_reply"],
    }), text=True, check=True, timeout=55, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
