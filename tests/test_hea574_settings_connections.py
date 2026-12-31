"""Exercise the native Settings route with synthetic chat history and no installed app."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


pytestmark = [
    pytest.mark.timeout(240),
    pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required"),
]


@pytest.fixture(scope="module")
def settings_binary(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("native-settings")
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "settings-connections"
    # Launch the existing Settings journey with typed defaults in its own process.
    driver = tmp_path / "SettingsConnectionsChecks.swift"
    source = (app / "Verification/SettingsConnectionsChecks.swift").read_text()
    driver.write_text(source.replace("@main @MainActor", "@MainActor", 1) + """
@main @MainActor
struct SettingsFixtureLaunch {
    static func main() {
        let args = CommandLine.arguments
        if args.count > 2 {
            precondition(UserDefaults.standard.object(forKey: args[2]) == nil, "Use a fresh defaults profile")
            if args.contains("--disable-notice") {
                UserDefaults.standard.register(defaults: [args[2]: false])
            }
        }
        SettingsConnectionsChecks.main()
    }
}
""")
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(driver),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    return binary


def run_settings(binary, home, case, *, notice_enabled=None):
    args = [str(binary), str(home)]
    metadata = case["metadata"]
    if notice_enabled is not None:
        args.append(metadata["flag"])
        if not notice_enabled:
            args.append("--disable-notice")
    subprocess.run(args, input=json.dumps({
        "draft": case["metadata"]["draft"],
        "prompt": case["inputs"]["prompt"],
        "reply": metadata["mock_reply"],
        "sleepNotice": metadata.get("sleep_notice"),
        "noticeEnabled": notice_enabled,
    }), text=True, check=True, timeout=20, env={
        "HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin",
    })


def test_hea574_settings_connections(settings_binary, tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea574-settings-connections.yaml").read_text())["cases"][0]
    run_settings(settings_binary, tmp_path, case)


def test_hea722_sleep_notice_precedes_telegram_linking(settings_binary, tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea722-mac-sleep-preference.yaml").read_text())["cases"][0]
    for enabled in (True, False):
        home = tmp_path / ("default" if enabled else "disabled")
        home.mkdir()
        run_settings(settings_binary, home, case, notice_enabled=enabled)
