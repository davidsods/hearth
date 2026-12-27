"""Compile the app scenes with fixture-only content, no daemon and no installed app."""

import plistlib
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_hea587_app_menu(tmp_path):
    app = ROOT / "HearthApp"
    binary = tmp_path / "Fixture.app/Contents/MacOS/Hearth"
    binary.parent.mkdir(parents=True)
    (binary.parents[1] / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": f"com.hearth.menu.fixture.{uuid.uuid4().hex}",
        "CFBundleExecutable": binary.name,
        "CFBundleName": "Hearth",
        "CFBundlePackageType": "APPL",
        "LSBackgroundOnly": True,
    }))
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/AppMenuChecks.swift"), str(app / "Hearth/HearthApp.swift"),
        str(app / "Hearth/HearthAppNavigation.swift"),
    ], check=True, timeout=180)
    case = yaml.safe_load((ROOT / "evals/features/hea587-app-menu.yaml").read_text())["cases"][0]
    modes = case["metadata"]["modes"]
    assert modes == ["workspace", "welcome", "disabled"]
    for mode in modes:
        home = tmp_path / mode
        home.mkdir()
        subprocess.run([str(binary), mode], check=True, timeout=15, env={
            "HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin",
        })
