"""Check that a new user can get through the setup wizard's Telegram step."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.timeout(300)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_typed_telegram_settings_finish_setup(tmp_path):
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    sources = project.split("/* Begin PBXSourcesBuildPhase section */")[1]
    names = set(sources.split("/* End PBXSourcesBuildPhase section */")[0].split())
    binary = tmp_path / "telegram-setup-checks"
    subprocess.run(
        [
            "swiftc", "-swift-version", "5", "-module-cache-path", str(tmp_path / "modules"),
            "-o", str(binary), str(app / "Verification/TelegramSetupChecks.swift"),
            str(app / "MapDirections/MapDirectionsContract.swift"),
            *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
              if path.name in names and path.name != "HearthApp.swift"),
        ],
        check=True, timeout=240,
    )
    home = tmp_path / "home"
    home.mkdir()
    # Keep the real user's token files and app settings out of reach.
    env = dict(os.environ, HOME=str(home), CFFIXED_USER_HOME=str(home))
    subprocess.run([str(binary), str(tmp_path / "support")], check=True, timeout=30, env=env)
