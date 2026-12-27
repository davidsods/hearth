"""Check setup status with synthetic permissions and isolated scope identities."""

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
def test_hea571_folder_status(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea571-folder-status.yaml").read_text())["cases"][0]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "folder-status"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/FolderStatusChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    labels = case["metadata"]["expected_labels"]
    subprocess.run([str(binary), str(tmp_path)], input=json.dumps(labels),
                   text=True, check=True, timeout=20, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


def test_setup_status_and_passive_probe_boundaries():
    source = (ROOT / "HearthApp/Hearth/FirstLaunchFlow.swift").read_text()
    files = source.split("case .files:", 1)[1].split("case .notifications:", 1)[0]
    assert "guard request else { return .pending }" in files
    assert files.index("guard request else") < min(files.index(token) for token in (
        "UserDefaults", "FileManager", "NSOpenPanel",
    ))
    assert "return .connected" not in files
    assert "ConnectionScopes" not in files
    assert "LabeledContent(connection.title, value: flow.statusLabel(connection))" in source
    assert "Workspace → Connections → Change Folders" in source
