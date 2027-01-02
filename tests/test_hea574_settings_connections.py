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
    pytest.mark.timeout(420),
    pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required"),
]


WAITING_FOR_ACCESS = "Hearth’s engine is running and is still checking your saved access choices."
MANAGED_ACCESS = "macOS grants full Calendar access"


def instrument_connections(path, tmp_path, anchors):
    # Add native layout markers to the compiled test copy. Cross-process accessibility
    # queries require macOS services that are unavailable in some local test sandboxes.
    source = path.read_text()
    for anchor, label_expression in anchors:
        assert source.count(anchor) == 1
        source = source.replace(anchor, f'{anchor}.background(SettingsLayoutMarker(label: {label_expression}))')
    output = tmp_path / path.name
    output.write_text(source)
    return output


@pytest.fixture(scope="module")
def settings_binary(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("native-settings")
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "settings-connections"
    workspace = instrument_connections(app / "Hearth/MacWorkspace.swift", tmp_path, [
        ('Text(engineStatus)', 'engineStatus'),
        ('Text("macOS grants full Calendar access and control of Mail. Choose one calendar for Hearth. Connect Mail to save your access choice. Mail handles sync. Sending requires approval.")', f'"{MANAGED_ACCESS}"'),
        ('Text("macOS grants full Calendar access and control of Mail. Hearth reads your selections locally. Mail handles sync. Sending requires approval.")', f'"{MANAGED_ACCESS}"'),
        ('Text("While this Mac is asleep, Hearth can’t reply on Telegram or run scheduled checks.")',
         '"While this Mac is asleep, Hearth can’t reply on Telegram or run scheduled checks."'),
    ])
    telegram = instrument_connections(app / "Hearth/TelegramConnection.swift", tmp_path, [
        ('Button("Link Telegram") { change { try store.begin(target: account) } }', '"Link Telegram"'),
    ])
    # Launch the existing Settings journey with typed defaults in its own process.
    driver = tmp_path / "SettingsConnectionsChecks.swift"
    source = (app / "Verification/SettingsConnectionsChecks.swift").read_text()
    # The current readiness check requires a live PID even with a fake launchctl.
    # Report the harness itself and use the matching marker to exercise managed controls.
    for old, new in (
        ('= "pid = 42"', r'= "pid = \(getpid())"'),
        ('encode(["42",', 'encode([String(getpid()),'),
        ('"Access controls unavailable"', f'"{WAITING_FOR_ACCESS}"'),
        ('MacWorkspace(store: store, navigation: navigation) {',
         'MacWorkspace(store: store, navigation: navigation, connectionStatus: {'),
        ('return .pending\n            }))', 'return .pending\n            })))'),
        ('if openConnections() != nil { content = await Task.detached { connectionContent() }.value }',
         'if let view = openConnections() { content = SettingsLayoutMarker.content(in: view) }'),
    ):
        assert old in source
        source = source.replace(old, new)
    driver.write_text(source.replace("@main @MainActor", "@MainActor", 1) + """
struct SettingsLayoutMarker: NSViewRepresentable {
    let label: String

    func makeNSView(context: Context) -> NSView {
        NSView()
    }

    func updateNSView(_ view: NSView, context: Context) {
        view.identifier = NSUserInterfaceItemIdentifier("settings-test:" + label)
    }

    @MainActor static func content(in view: NSView) -> [String] {
        let prefix = "settings-test:"
        func markers(_ node: NSView) -> [NSView] {
            guard !node.isHidden else { return [] }
            if node.identifier?.rawValue.hasPrefix(prefix) == true, !node.bounds.isEmpty { return [node] }
            return node.subviews.flatMap(markers)
        }
        return markers(view).sorted {
            $0.convert($0.bounds, to: nil).midY > $1.convert($1.bounds, to: nil).midY
        }.map { String($0.identifier!.rawValue.dropFirst(prefix.count)) }
    }
}

@main @MainActor
struct SettingsFixtureLaunch {
    static func main() {
        // This navigation fixture drives Settings buttons by position. Keep the
        // unrelated Touch ID checkbox out of its synthetic menu.
        UserDefaults.standard.register(defaults: [AppLock.flag: false])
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
        str(workspace),
        str(telegram),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name not in {"HearthApp.swift", workspace.name, telegram.name}),
    ], check=True, timeout=360)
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


def test_hea802_settings_and_workspace_render_light_and_keep_accessible_routes(tmp_path):
    from test_hea506_mac_workspace import build_workspace

    case = yaml.safe_load((ROOT / "evals/features/hea802-settings-salt-cobalt.yaml").read_text())["cases"][0]
    fixture = tmp_path / "settings.json"
    history = [
        {"role": "user", "content": case["inputs"]["prompt"]},
        {"role": "assistant", "content": case["metadata"]["mock_reply"]},
    ]
    fixture.write_text(json.dumps({"messages": [], "replyPrefix": "", "history": history}))
    binary = tmp_path / "settings-appearance"
    build_workspace(ROOT / "HearthApp/Verification/WorkspaceChecks.swift", binary, tmp_path / "modules", timeout=360)
    for repeat in range(5):
        home = tmp_path / f"run-{repeat}"
        home.mkdir()
        (home / "local-chat-v3.json").write_text(json.dumps(history))
        subprocess.run(
            [str(binary), "settings-appearance", str(fixture), str(home), str(home), sys.executable],
            check=True, timeout=15, env={
                "HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin",
            },
        )
