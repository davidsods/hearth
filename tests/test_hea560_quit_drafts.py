"""Exercise native quit and restart with synthetic histories and an isolated app."""

import json
import plistlib
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from test_hea506_mac_workspace import stage_workspace_guards

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def quit_harness(tmp_path_factory):
    build_dir = tmp_path_factory.mktemp("quit-harness")
    binary = build_dir / "HearthQuitFixture"
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(build_dir / "modules"), "-o", str(binary),
        str(app / "Verification/QuitDraftChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name not in {"HearthApp.swift", "HearthServices.swift"}),
    ], check=True, timeout=180)
    return binary, stage_workspace_guards(build_dir)


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
@pytest.mark.parametrize(("dataset", "shipped_defaults"), [
    pytest.param("hea762-mac-quit-with-sheet-open", False, id="hea762-dialog-and-drafts"),
    pytest.param("hea819-mac-quit-draft-restoration", True, id="hea819-shipped-defaults"),
    pytest.param("hea838-mac-quit-draft-verification", True, id="hea838-recorded-reply"),
    pytest.param("hea847-mac-quit-draft-proof", True, id="hea847-recorded-reply"),
])
def test_quit_with_dialog_and_restore_drafts(tmp_path, quit_harness, dataset, shipped_defaults):
    case = yaml.safe_load((ROOT / "evals/features" / f"{dataset}.yaml").read_text())["cases"][0]
    compiled, guards = quit_harness
    bundle = tmp_path / "HearthQuitFixture.app"
    binary = bundle / "Contents/MacOS/HearthQuitFixture"
    binary.parent.mkdir(parents=True)
    (bundle / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": f"com.hearth.quit-fixture.{uuid4().hex}",
        "CFBundleExecutable": binary.name,
        "CFBundlePackageType": "APPL",
    }))
    shutil.copy2(compiled, binary)
    meta = case["metadata"]
    fixture = json.dumps(dict(prompt=case["inputs"]["prompt"], unsent=meta["unsent"],
                              inFlight=meta["in_flight"], reply=meta["mock_reply"],
                              shippedDefaults=shipped_defaults))
    env = dict.fromkeys(("HOME", "CFFIXED_USER_HOME", "XDG_CONFIG_HOME", "TMPDIR"), str(tmp_path))
    env["PATH"] = "/usr/bin:/bin"

    def command(mode, profile):
        return [str(binary), str(tmp_path / profile), mode, str(guards), sys.executable]

    def launch(mode, profile):
        return subprocess.run(command(mode, profile), input=fixture, text=True, check=True, timeout=5, env=env)

    with subprocess.Popen(command("search-script", "search"), text=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, env=env) as process:
        try:
            process.stdin.write(fixture)
            process.stdin.close()
            assert select.select([process.stdout], [], [], 5)[0], "Find in Chats did not open"
            ready = "Find in Chats open with reply in flight" if shipped_defaults else "Find in Chats open"
            assert process.stdout.readline().strip() == ready, f"Quit harness exit status: {process.poll()}"
            start = time.monotonic()
            quit_result = subprocess.run(
                ["osascript", "-e", f'tell application {json.dumps(str(bundle))} to quit'],
                capture_output=True, text=True, timeout=5, env=env,
            )
            if quit_result.returncode == 0:
                assert process.wait(timeout=max(0, 5 - (time.monotonic() - start))) == 0
            else:
                assert any(f"({code})" in quit_result.stderr for code in (-1743, -600, -10810)), quit_result.stderr
                print(f"Apple Events unavailable ({quit_result.stderr.strip()}); exercising AppKit Quit directly")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
    if quit_result.returncode != 0:
        launch("search-menu", "search-fallback")
        launch("reopen", "search-fallback")
    else:
        launch("reopen", "search")
    if not shipped_defaults:
        launch("modal", "modal")
    launch("cancel", "cancel")
    launch("reopen", "cancel")
