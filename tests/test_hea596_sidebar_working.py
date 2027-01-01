"""Exercise the native sidebar busy state with synthetic histories and no installed app."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.timeout(240)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required")
def test_hea596_sidebar_working(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea596-sidebar-working.yaml").read_text())["cases"][0]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    driver = tmp_path / "SidebarWorkingChecks.swift"
    source = (app / "Verification" / driver.name).read_text()
    # Run the existing journey with AppKit's in-process accessibility tree.
    # This asks SwiftUI to build the same nodes without a system AX session.
    inspector_start = source.index("    // Ask AX for this process only.")
    inspector_end = source.index("    static func verify()", inspector_start)
    source = source[:inspector_start] + '''    static func inspect(_ root: NSView) -> [String] {
        var texts: [String] = []
        func visit(_ node: NSObject) {
            func attribute(_ name: String) -> Any? {
                let selector = NSSelectorFromString(name)
                guard node.responds(to: selector) else { return nil }
                return node.perform(selector)?.takeUnretainedValue()
            }
            let role = attribute("accessibilityRole") as? String
            let label = attribute("accessibilityLabel") as? String ?? ""
            if role == "AXButton" { texts.append("button:" + label) }
            if role == "AXStaticText" || role == "AXHeading" {
                texts.append("text:" + (attribute("accessibilityValue") as? String ?? label))
            }
            for child in attribute("accessibilityChildren") as? [NSObject] ?? [] { visit(child) }
        }
        visit(root)
        return texts
    }

''' + source[inspector_end:]
    replacements = {
        'app.setActivationPolicy(.accessory)': '''app.setActivationPolicy(.accessory)
        app.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))''',
        "await Task.detached { inspect() }.value": "inspect(view)",
        # Enable the card action and let ordinary text fall through to the held synthetic replies.
        'MacChecks.Runtime(enabled: { false }, running: { fatalError("Service") }, run: { request in':
            '''MacChecks.Runtime(enabled: { true }, running: { fatalError("Service") }, run: { request in
                if request["action"] == "say" { return "" }''',
    }
    for original, replacement in replacements.items():
        assert source.count(original) == 1
        source = source.replace(original, replacement)
    driver.write_text(source)
    binary = tmp_path / "sidebar-working"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(driver),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    guards = tmp_path / "chat-guards"
    guard_phase = json.loads(subprocess.check_output(
        ["plutil", "-extract", "objects.E10000000000000000000083", "json", "-o", "-", str(app / "Hearth.xcodeproj/project.pbxproj")],
        text=True,
    ))
    env = dict(os.environ, SCRIPT_OUTPUT_FILE_0=str(guards))
    for index, path in enumerate(guard_phase["inputPaths"]):
        env[f"SCRIPT_INPUT_FILE_{index}"] = path.replace("$(SRCROOT)", str(app))
    subprocess.run([guard_phase["shellPath"], "-c", guard_phase["shellScript"]], env=env, check=True, timeout=15)
    # Keep the staged guards ahead of any hearth_nb package installed in the test venv.
    (guards / "hearth_nb/__init__.py").touch()
    subprocess.run([str(binary), str(tmp_path), str(guards), sys.executable], input=json.dumps({
        "title": case["inputs"]["prompt"], "reply": case["metadata"]["mock_reply"],
    }), text=True, check=True, timeout=40, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
