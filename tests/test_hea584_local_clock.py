"""Exercise the native local reply prompt with synthetic histories and no installed app."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _swift_sources(app: Path) -> list[str]:
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split(
        "/* End PBXSourcesBuildPhase section */"
    )[0]
    source_names = set(phase.split())
    return [
        str(path)
        for path in sorted((app / "Hearth").glob("*.swift"))
        if path.name in source_names and path.name != "HearthApp.swift"
    ]


def _run_clock_fixture(tmp_path: Path, case: dict) -> None:
    app = ROOT / "HearthApp"
    binary = tmp_path / "local-clock"
    subprocess.run(
        [
            "swiftc",
            "-swift-version",
            "5",
            "-whole-module-optimization",
            "-module-cache-path",
            str(tmp_path / "modules"),
            "-o",
            str(binary),
            str(app / "Verification/LocalClockChecks.swift"),
            str(app / "MapDirections/MapDirectionsContract.swift"),
            *_swift_sources(app),
        ],
        check=True,
        timeout=180,
    )
    subprocess.run(
        [str(binary), str(tmp_path)],
        input=json.dumps(
            {
                "prompt": case["inputs"]["prompt"],
                "reply": case["metadata"]["mock_reply"],
            }
        ),
        text=True,
        check=True,
        timeout=45,
        env={
            "HOME": str(tmp_path),
            "CFFIXED_USER_HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "PATH": "/usr/bin:/bin",
        },
    )


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_hea584_local_clock(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea584-mac-local-clock.yaml").read_text())["cases"][0]
    _run_clock_fixture(tmp_path, case)


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_hea584_chat_current_date_fixture(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea584-mac-chat-current-date.yaml").read_text())["cases"][0]
    _run_clock_fixture(tmp_path, case)