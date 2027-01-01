"""Exercise the native Copy reply action with synthetic histories and no installed app."""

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
def test_hea624_copy_reply(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea624-mac-copy-reply.yaml").read_text())["cases"][0]
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    driver = tmp_path / "CopyReplyChecks.swift"
    source = (app / "Verification" / driver.name).read_text()
    # Inspect the real SwiftUI accessibility elements without a system AX session.
    inspector_start = source.index("    // Ask AX for this process only.")
    inspector_end = source.index("    static func verify()", inspector_start)
    source = source[:inspector_start] + '''    static func buttons(containing marker: String, in root: NSView) -> [NSObject] {
        var matches: [NSObject] = []
        func visit(_ node: NSObject) {
            let labels = ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"]
            if attribute("accessibilityRole", of: node) as? String == "AXButton",
               labels.contains(where: { (attribute($0, of: node) as? String)?.contains(marker) == true }) {
                matches.append(node)
            }
            for child in attribute("accessibilityChildren", of: node) as? [NSObject] ?? [] { visit(child) }
        }
        visit(root)
        return matches
    }

    static func attribute(_ name: String, of node: NSObject) -> Any? {
        guard node.responds(to: NSSelectorFromString(name)) else { return nil }
        return node.value(forKey: name)
    }

''' + source[inspector_end:]
    press_start = source.index("            func press(")
    press_end = source.index("            try await settle()\n            try await press(", press_start)
    source = source[:press_start] + r'''            func press(_ label: String) async throws {
                let matches = buttons(containing: label, in: view)
                precondition(matches.count == 1, "Expected one \(label), found \(matches.count)")
                let button = matches[0]
                let frame = (attribute("accessibilityFrame", of: button) as! NSValue).rectValue
                let point = panel.convertPoint(fromScreen: CGPoint(x: frame.midX, y: frame.midY))
                precondition(view.bounds.contains(view.convert(point, from: nil)), "Offscreen button")
                let action = NSSelectorFromString("accessibilityPerformPress")
                precondition(button.responds(to: action))
                _ = button.perform(action)
                try await settle()
            }
''' + source[press_end:]
    replacements = {
        'app.setActivationPolicy(.accessory)': '''app.setActivationPolicy(.accessory)
        app.accessibilitySetValue(true, forAttribute: .init(rawValue: "AXEnhancedUserInterface"))''',
        'await Task.detached { frames(containing: "Copy failed", buttonsOnly: true) }.value':
            'buttons(containing: "Copy failed", in: view)',
        'await Task.detached { frames(containing: "Copy reply", buttonsOnly: true).count }.value':
            'buttons(containing: "Copy reply", in: view).count',
    }
    for original, replacement in replacements.items():
        assert source.count(original) == 1
        source = source.replace(original, replacement)
    driver.write_text(source)
    binary = tmp_path / "copy-reply"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(driver),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    subprocess.run([str(binary), str(tmp_path)], input=json.dumps({
        "prompt": case["inputs"]["prompt"],
        "reply": case["metadata"]["mock_reply"],
    }), text=True, check=True, timeout=65, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
