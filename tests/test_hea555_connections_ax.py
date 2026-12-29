"""Exercise the native Connections accessibility hierarchy with synthetic histories and no installed app."""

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
def test_hea555_connections_ax(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea555-mac-connections-ax.yaml").read_text())["cases"][0]
    recovery = yaml.safe_load((ROOT / "evals/features/hea567-connections-fallback.yaml").read_text())["cases"][0]
    connect = yaml.safe_load((ROOT / "evals/features/hea604-connections-connect-action.yaml").read_text())["cases"][0]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "connections-ax"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/ConnectionsAXChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    for fixture, key in [(case, "mixed"), (recovery, "fallback"), (connect, "connect")]:
        home = tmp_path / key
        home.mkdir()
        # HEA-604 relaunches the binary on the same home: restart restores Connected, revoked clears the preference.
        for phase in (["first", "restart", "revoked"] if key == "connect" else ["first"]):
            subprocess.run([str(binary), str(home), phase], input=json.dumps({
                "title": fixture["inputs"]["prompt"], key: fixture["metadata"][key],
                "reply": fixture["metadata"]["mock_reply"],
            }), text=True, check=True, timeout=25, env={
                "HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin",
            })
