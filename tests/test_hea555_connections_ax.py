"""Exercise the native Connections accessibility hierarchy with synthetic histories and no installed app."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required"
)


@pytest.fixture(scope="module")
def connections_binary(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("connections-ax-build")
    app = ROOT / "HearthApp"
    project = (app / "Hearth.xcodeproj/project.pbxproj").read_text()
    phase = project.split("/* Begin PBXSourcesBuildPhase section */")[1].split("/* End PBXSourcesBuildPhase section */")[0]
    binary = tmp_path / "connections-ax"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary),
        str(app / "Verification/ConnectionsAXChecks.swift"),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=180)
    return binary


@pytest.mark.timeout(420)
def test_hea555_connections_ax(tmp_path, connections_binary):
    binary = connections_binary
    case = yaml.safe_load((ROOT / "evals/features/hea555-mac-connections-ax.yaml").read_text())["cases"][0]
    recovery = yaml.safe_load((ROOT / "evals/features/hea567-connections-fallback.yaml").read_text())["cases"][0]
    connect = yaml.safe_load((ROOT / "evals/features/hea604-connections-connect-action.yaml").read_text())["cases"][0]
    retry = yaml.safe_load((ROOT / "evals/features/hea698-connections-retry-and-scopes.yaml").read_text())["cases"][0]
    # HEA-604: native buttons join the Tab order only when keyboard navigation is on. Report it on for the
    # connect check's own process by answering AppleKeyboardUIMode reads inside that process. Nothing is written
    # to any preferences domain, so the user's keyboard settings are untouched.
    keyboard_nav = tmp_path / "keyboard-nav.dylib"
    keyboard_nav_source = tmp_path / "keyboard-nav.c"
    keyboard_nav_source.write_text(r"""
#include <CoreFoundation/CoreFoundation.h>
static int is_keyboard_mode(CFStringRef key) {
    return key && CFStringCompare(key, CFSTR("AppleKeyboardUIMode"), 0) == kCFCompareEqualTo;
}
static CFNumberRef keyboard_mode_on(void) {
    int two = 2;
    return CFNumberCreate(NULL, kCFNumberIntType, &two);
}
static CFPropertyListRef nav_copy_value(CFStringRef key, CFStringRef app, CFStringRef user, CFStringRef host) {
    if (is_keyboard_mode(key)) return keyboard_mode_on();
    return CFPreferencesCopyValue(key, app, user, host);
}
static CFPropertyListRef nav_copy_app_value(CFStringRef key, CFStringRef app) {
    if (is_keyboard_mode(key)) return keyboard_mode_on();
    return CFPreferencesCopyAppValue(key, app);
}
static CFIndex nav_integer(CFStringRef key, CFStringRef app, Boolean *valid) {
    if (is_keyboard_mode(key)) { if (valid) *valid = true; return 2; }
    return CFPreferencesGetAppIntegerValue(key, app, valid);
}
#define INTERPOSE(replacement, replacee) \
    __attribute__((used)) static struct { const void *replacement; const void *replacee; } \
    _interpose_##replacee __attribute__((section("__DATA,__interpose"))) = \
    { (const void *)(unsigned long)&replacement, (const void *)(unsigned long)&replacee };
INTERPOSE(nav_copy_value, CFPreferencesCopyValue)
INTERPOSE(nav_copy_app_value, CFPreferencesCopyAppValue)
INTERPOSE(nav_integer, CFPreferencesGetAppIntegerValue)
""")
    subprocess.run(["cc", "-dynamiclib", "-o", str(keyboard_nav), str(keyboard_nav_source),
                    "-framework", "CoreFoundation"], check=True, timeout=60)
    for fixture, key in [(case, "mixed"), (recovery, "fallback"), (connect, "connect"), (retry, "connect")]:
        home = tmp_path / (key if fixture is not retry else "connect-hea698")
        home.mkdir()
        # HEA-604 relaunches the binary on the same home: restart restores Connected, revoked clears the preference.
        for phase in (["first", "restart", "revoked"] if key == "connect" else ["first"]):
            env = {"HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin"}
            if key == "connect":
                env["DYLD_INSERT_LIBRARIES"] = str(keyboard_nav)
            subprocess.run([str(binary), str(home), phase], input=json.dumps({
                "title": fixture["inputs"]["prompt"], key: fixture["metadata"][key],
                "reply": fixture["metadata"]["mock_reply"],
            }), text=True, check=True, timeout=60 if key == "connect" else 25, env=env)


@pytest.mark.timeout(240)
def test_hea715_files_connect_and_disconnect(tmp_path, connections_binary):
    case = yaml.safe_load((ROOT / "evals/features/hea715-connections-whole-service-buttons.yaml").read_text())["cases"][0]
    metadata = case["metadata"]
    subprocess.run([str(connections_binary), str(tmp_path)], input=json.dumps({
        "title": case["inputs"]["prompt"],
        "reply": metadata["mock_reply"],
        "files": metadata["files"],
    }), text=True, check=True, timeout=30, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


@pytest.mark.timeout(240)
def test_hea796_calendar_and_email_connect_and_disconnect(tmp_path, connections_binary):
    dataset = ROOT / "evals/features/hea796-connections-calendar-email-rows.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    metadata = case["metadata"]
    subprocess.run([str(connections_binary), str(tmp_path)], input=json.dumps({
        "title": case["inputs"]["prompt"],
        "reply": metadata["mock_reply"],
        "calendarEmail": metadata["calendarEmail"],
    }), text=True, check=True, timeout=40, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


@pytest.mark.timeout(240)
def test_hea787_connections_engine_recovery(tmp_path, connections_binary):
    case = yaml.safe_load((ROOT / "evals/features/hea787-connections-engine-retry.yaml").read_text())["cases"][0]
    metadata = case["metadata"]
    subprocess.run([str(connections_binary), str(tmp_path)], input=json.dumps({
        "title": case["inputs"]["prompt"],
        "reply": metadata["mock_reply"],
        "engineRecovery": metadata["engineRecovery"],
    }), text=True, check=True, timeout=30, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


def _run_default_rows_connections_case(tmp_path, connections_binary, dataset: Path) -> None:
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    metadata = case["metadata"]
    subprocess.run([str(connections_binary), str(tmp_path)], input=json.dumps({
        "title": case["inputs"]["prompt"],
        "reply": metadata["mock_reply"],
        "defaultRows": metadata["defaultRows"],
    }), text=True, check=True, timeout=40, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


@pytest.mark.timeout(240)
def test_hea824_connections_recovery_opens_advanced_and_bounds_marker_wait(tmp_path, connections_binary):
    dataset = ROOT / "evals/features/hea824-connections-engine-wait.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    metadata = case["metadata"]
    subprocess.run([str(connections_binary), str(tmp_path)], input=json.dumps({
        "title": case["inputs"]["prompt"],
        "reply": metadata["mock_reply"],
        "engineWait": metadata["engineWait"],
    }), text=True, check=True, timeout=35, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
        "XCTestConfigurationFilePath": str(tmp_path / "synthetic.xctestconfiguration"),
    })


@pytest.mark.timeout(240)
def test_hea840_calendar_selection(tmp_path, connections_binary):
    dataset = ROOT / "evals/features/hea840-connections-calendar-selection.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    metadata = case["metadata"]
    subprocess.run([str(connections_binary), str(tmp_path)], input=json.dumps({
        "title": case["inputs"]["prompt"],
        "reply": metadata["mock_reply"],
        "calendars": metadata["calendars"],
    }), text=True, check=True, timeout=40, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


@pytest.mark.timeout(240)
def test_hea827_composer_and_review_links(tmp_path, connections_binary):
    dataset = ROOT / "evals/features/hea827-mac-accessibility-labels.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    subprocess.run([str(connections_binary), str(tmp_path)], input=json.dumps({
        "title": case["inputs"]["prompt"],
        "reply": case["metadata"]["mock_reply"],
        "workspaceLabels": True,
    }), text=True, check=True, timeout=30, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    })


@pytest.mark.timeout(480)
def test_hea797_fresh_connections_and_independent_rollback(tmp_path, connections_binary):
    # HEA-813 and HEA-832 each get an isolated synthetic profile (separate HOME/support trees).
    for dataset in (
        ROOT / "evals/features/hea813-connections-mac-verification.yaml",
        ROOT / "evals/features/hea832-connections-verification.yaml",
    ):
        home = tmp_path / dataset.stem
        home.mkdir()
        _run_default_rows_connections_case(home, connections_binary, dataset)
