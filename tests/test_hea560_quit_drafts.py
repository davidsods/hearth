"""Exercise the native quit lifecycle with synthetic histories and no installed app."""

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
def test_hea560_quit_drafts(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea560-mac-quit-drafts.yaml").read_text())["cases"][0]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "quit-drafts"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/QuitDraftChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name not in {"HearthApp.swift", "HearthServices.swift"}),
    ], check=True, timeout=180)
    meta = case["metadata"]
    fixture = json.dumps(dict(prompt=case["inputs"]["prompt"], other=meta["other"],
                              unsent=meta["unsent"], failed=meta["failed"], reply=meta["mock_reply"]))

    def launch(mode):
        return subprocess.run([str(binary), str(tmp_path / "profile"), mode], input=fixture,
                              text=True, stdout=subprocess.PIPE, check=True, timeout=20, env={
            "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
            "PATH": "/usr/bin:/bin",
        }).stdout.splitlines()

    assert launch("seed") == ["seeded", "terminated"]

    def profile():
        return {p: p.read_bytes() for p in (tmp_path / "profile").rglob("*") if p.is_file()}

    saved = profile()
    assert len(saved) == 2
    for mode in ("drafts", "unsent", "failed"):
        before = launch(mode)
        after = launch("reopen")
        assert after == ["history intact, drafts empty", "terminated"], after
        assert before == ["drafts ready", "workspace", "returned", "discard", "terminated"], before
        assert profile() == saved
