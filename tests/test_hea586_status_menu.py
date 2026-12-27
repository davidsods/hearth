"""Inspect native status and Settings controls with inert action receivers."""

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
def test_hea586_status_menu(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea586-status-menu.yaml").read_text())["cases"][0]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "status-menu"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/StatusMenuChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    subprocess.run([str(binary), str(tmp_path)], input=json.dumps({
        key: case["metadata"][key] for key in ("menu", "advanced", "uninstall")
    }), text=True, check=True, timeout=20, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


def test_both_uninstall_paths_still_require_confirmation():
    app = ROOT / "HearthApp/Hearth"
    model = (app / "StatusMenuModel.swift").read_text().split("static func perform(")[1]
    state = (app / "AppState.swift").read_text()
    for command, handler, mode in (
        ("uninstallKeepData", "runUninstallKeepData", "keepData"),
        ("removeEverything", "runRemoveEverything", "removeEverything"),
    ):
        dispatch = model.split(f"case .{command}:")[1].split("case ")[0]
        assert f"await appState.{handler}()" in dispatch
        body = state.split(f"func {handler}()")[1].split("func ")[0]
        assert f"HearthUninstallService.confirmThenRun(mode:.{mode}," in "".join(body.split())
    service = (app / "HearthUninstallService.swift").read_text().split("func confirmThenRun(")[1]
    guard = service.index("guard response == .alertFirstButtonReturn else { return nil }")
    assert 'alert.addButton(withTitle: "Cancel")' in service[:guard]
    assert "let response = alert.runModal()" in service[:guard]
    assert guard < service.index("openUninstallInTerminal(") < service.index("runBashScript(")
