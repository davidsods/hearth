"""Bundled daemon layout and install script defaults (HEA-30)."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_install_script_default_bundled_mode():
    text = (REPO / "scripts/install-dev.sh").read_text(encoding="utf-8")
    assert 'HEARTH_INSTALL_MODE="${HEARTH_INSTALL_MODE:-bundled}"' in text
    assert "download_release_zip_public" in text
    assert "bundled_download_failed_die" in text
    assert "run_mac_preflight" in text
    assert "hearth-daemon-preflight" in text


def test_default_install_output_avoids_gh_auth():
    text = (REPO / "scripts/install-dev.sh").read_text(encoding="utf-8")
    bundled_block = text.split('if [[ "${HEARTH_INSTALL_MODE}" == "bundled" ]]; then')[1].split("return 0")[0]
    lower = bundled_block.lower()
    assert "gh auth login" not in lower
    assert "github_token" not in lower
    assert "private repo" not in lower


@pytest.mark.timeout(330)  # builds wheels and a venv
def test_ci_bundled_smoke_script():
    proc = subprocess.run(
        ["bash", str(REPO / "scripts/ci-bundled-daemon-smoke.sh")],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "bundled daemon smoke OK" in proc.stdout
    assert "gh " not in (REPO / "scripts/hearth-daemon-bootstrap-bundled.sh").read_text()


@pytest.mark.timeout(600)
def test_ci_bundled_nb_smoke_script():
    proc = subprocess.run(
        ["bash", str(REPO / "scripts/ci-bundled-nb-smoke.sh")],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=540,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "bundled hearth-nb smoke OK" in proc.stdout


def test_daemon_layout_valid_for_bundle(tmp_path):
    from hearth_daemon.install_state import bundled_layout_valid, daemon_layout_valid

    bundle = tmp_path / "hearth-daemon"
    (bundle / "wheels").mkdir(parents=True)
    (bundle / "manifest.json").write_text("{}", encoding="utf-8")
    assert bundled_layout_valid(bundle)
    assert daemon_layout_valid(bundle)


@pytest.fixture
def signable_app(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("requires macOS code signing")
    app = tmp_path / "Hearth Test.app"
    contents = app / "Contents"
    host = contents / "Helpers/HearthNBHost.app"
    host_binary = host / "Contents/MacOS/HearthNBHost"
    host_binary.parent.mkdir(parents=True)
    (host / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "com.hearth.app.nb-host", "CFBundlePackageType": "APPL",
        "CFBundleExecutable": "HearthNBHost",
    }))
    (contents / "MacOS").mkdir()
    (contents / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "com.hearth.app", "CFBundlePackageType": "APPL", "CFBundleExecutable": "Hearth",
    }))
    subprocess.run([
        "clang", "-x", "objective-c", "-fobjc-arc", "-arch", "arm64", "-arch", "x86_64",
        "-Wall", "-Wextra", "-Werror", "-framework", "Foundation",
        REPO / "scripts/hearth-nb-host.c", "-o", host_binary,
    ], check=True, capture_output=True)
    shutil.copy2(host_binary, contents / "MacOS/Hearth")
    return app, host


def test_adhoc_signing_omits_keychain_entitlements(signable_app):
    app, host = signable_app
    embedded = host / "Contents/embedded.provisionprofile"
    embedded.write_bytes(b"stale profile")
    subprocess.run(
        ["bash", REPO / "scripts/codesign-hearth-app.sh", app], check=True, capture_output=True,
        env=os.environ | {"HEARTH_CODE_SIGN_IDENTITY": "-",
                          "HEARTH_CODE_SIGN_ENTITLEMENTS": str(REPO / "HearthApp/Hearth/Hearth.entitlements"),
                          "HEARTH_NB_HOST_PROVISIONING_PROFILE": str(embedded.with_name("ignored"))},
    )
    assert not embedded.exists()
    subprocess.run(["codesign", "--verify", "--deep", "--strict", app], check=True, capture_output=True)
    for binary in (app, host):
        signature = subprocess.run(
            ["codesign", "-d", "--entitlements", "-", "--xml", binary], check=True, capture_output=True,
        ).stdout
        assert not signature or "keychain-access-groups" not in plistlib.loads(signature)


@pytest.mark.parametrize("with_profile", [False, True])
def test_real_identity_attaches_resolved_host_entitlements(signable_app, tmp_path, with_profile):
    app, host = signable_app
    calls = tmp_path / "signing.jsonl"
    profile = tmp_path / "HearthNBHost.provisionprofile"
    profile.write_bytes(b"fixture profile")
    stub = tmp_path / "codesign"
    stub.write_text(f"""#!{sys.executable}
import json, pathlib, plistlib, sys
args = sys.argv[1:]
if args[0] == "-dv":
    print("TeamIdentifier=ABCD123456", file=sys.stderr)
else:
    entitlements = None
    if "--entitlements" in args:
        entitlements = plistlib.loads(pathlib.Path(args[args.index("--entitlements") + 1]).read_bytes())
    embedded = (pathlib.Path(args[-1]) / "Contents/embedded.provisionprofile").is_file()
    with open({str(calls)!r}, "a") as f:
        f.write(json.dumps([args, entitlements, embedded]) + "\\n")
""")
    stub.chmod(0o755)
    subprocess.run(
        ["bash", REPO / "scripts/codesign-hearth-app.sh", app], check=True, capture_output=True,
        env=os.environ | {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HEARTH_CODE_SIGN_IDENTITY": "Developer ID Application: Test (ABCD123456)",
            "HEARTH_CODE_SIGN_ENTITLEMENTS": "",
            "HEARTH_NB_HOST_PROVISIONING_PROFILE": str(profile) if with_profile else "",
        },
    )
    signed = [json.loads(line) for line in calls.read_text().splitlines()]
    host_args, host_entitlements, embedded = next(
        (args, ent, embedded) for args, ent, embedded in signed if args[-1] == str(host)
    )
    assert host_args[-1] == str(host)
    assert host_args[host_args.index("--options") + 1] == "runtime"
    assert host_args[host_args.index("--identifier") + 1] == "com.hearth.app.nb-host"
    expected = {"keychain-access-groups": ["ABCD123456.com.hearth.app"]} if with_profile else None
    assert embedded == with_profile
    if with_profile:
        assert (host / "Contents/embedded.provisionprofile").read_bytes() == profile.read_bytes()
        expected.update({
            "com.apple.application-identifier": "ABCD123456.com.hearth.app.nb-host",
            "com.apple.developer.team-identifier": "ABCD123456",
        })
    assert host_entitlements == expected
    assert signed[-1][0][-1] == str(app)


def test_real_identity_without_profile_warns_and_omits_keychain_groups(signable_app, tmp_path):
    app, host = signable_app
    stub = tmp_path / "codesign"
    stub.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1] == "-dv":
    print("TeamIdentifier=ABCD123456", file=sys.stderr)
""")
    stub.chmod(0o755)
    env = os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}",
                        "HEARTH_CODE_SIGN_IDENTITY": "Developer ID Application: Test (ABCD123456)"}
    env.pop("HEARTH_NB_HOST_PROVISIONING_PROFILE", None)
    proc = subprocess.run(["bash", REPO / "scripts/codesign-hearth-app.sh", app], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "without keychain-access-groups" in proc.stdout
    missing = tmp_path / "missing.provisionprofile"
    proc = subprocess.run(["bash", REPO / "scripts/codesign-hearth-app.sh", app], capture_output=True, text=True,
                          env=env | {"HEARTH_NB_HOST_PROVISIONING_PROFILE": str(missing)})
    assert proc.returncode != 0
    assert "missing or unreadable" in proc.stderr
