"""HEA-270: MapKit search fallback ambiguity (PR #423 review minors).

Compiles the Swift helper with its matcher tests (swiftc, Command Line Tools) and runs them.
Skipped where swiftc is unavailable (Linux CI); the macOS build compiles the helper itself.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "HearthApp" / "MapDirections"

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swiftc") is None,
    reason="needs macOS swiftc with MapKit",
)


def test_mapkit_fallback_matcher_rejects_ambiguous_results(tmp_path: Path) -> None:
    binary = tmp_path / "mapkit-fallback-match-tests"
    compile_cmd = [
        "swiftc",
        "-D",
        "HEA270_MATCH_TESTS",
        str(SRC / "MapDirectionsContract.swift"),
        str(SRC / "mapkit-directions.swift"),
        str(SRC / "MapKitFallbackMatchTests.swift"),
        "-o",
        str(binary),
        "-framework",
        "MapKit",
        "-framework",
        "CoreLocation",
    ]
    built = subprocess.run(compile_cmd, capture_output=True, text=True, timeout=300)
    assert built.returncode == 0, built.stderr
    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "all MapKit fallback matcher tests passed" in run.stdout


def test_mapkit_helper_still_compiles(tmp_path: Path) -> None:
    built = subprocess.run(
        [
            "swiftc",
            "-typecheck",
            str(SRC / "MapDirectionsContract.swift"),
            str(SRC / "mapkit-directions.swift"),
            "-framework",
            "MapKit",
            "-framework",
            "CoreLocation",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert built.returncode == 0, built.stderr
