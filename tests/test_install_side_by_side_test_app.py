"""Run the same-account test installer against a local origin and stub Mac tools (HEA-687)."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install-side-by-side-test-app.sh"
BUNDLE_ID = "com.hearth.app.sidebyside-test"
SECRET = "synthetic-secret-value"

# Text-file stand-in for PlistBuddy: "Set/Add :Key [type] value" and "Print :Key" over key=value lines.
PLISTBUDDY = r"""
f="${@: -1}"; touch "$f"
while [ "$#" -gt 1 ]; do
  [ "$1" = -c ] || { shift; continue; }
  read -r op key val <<< "$2"; key="${key#:}"; shift 2
  case "$op" in
    Print) grep "^$key=" "$f" | cut -d= -f2- || exit 1; grep -q "^$key=" "$f" || exit 1 ;;
    Add) val="${val#* }"; echo "$key=$val" >> "$f" ;;
    Set) grep -v "^$key=" "$f" > "$f.tmp" || true; echo "$key=$val" >> "$f.tmp"; mv "$f.tmp" "$f" ;;
  esac
done
"""

LAUNCHER_ENTITLEMENTS = {
    "com.apple.security.app-sandbox": True,
    "com.apple.security.network.client": True,
}

ENGINE_ROOT = "Contents/Resources/hearth-nb"
ENGINE_ARCHES = ("arm64", "x86_64")
ENGINE_ENTITLEMENTS = {
    "com.apple.security.app-sandbox": True,
    "com.apple.security.inherit": True,
}

# Model the platform's signing interface and keep results alongside the fixture
# so they travel with the bundle and can be inspected or damaged between runs.
CODESIGN = r"""
target="${@: -1}"
case "$1" in
  -d)
    if [[ -d "$target" ]]; then
      if [[ "$2" == --architecture && -f "$target/entitlements.$3.copy" ]]; then
        exec cat "$target/entitlements.$3.copy"
      fi
      exec cat "$target/entitlements.copy"
    fi
    exec cat "$target.entitlements.copy"
    ;;
  --verify)
    if [[ -d "$target" ]]; then
      [ -x "$target/Contents/MacOS/Hearth" ] || exit 3
      echo "verify-$(basename "$target")" >> "$CALLS"
    else
      [ -x "$target" ] && [ -f "$target.signature" ] || exit 3
    fi
    ;;
  --force)
    entitlements=""
    while [ "$#" -gt 1 ]; do
      [ "$1" != --entitlements ] || entitlements="$2"
      shift
    done
    if [[ -d "$target" ]]; then
      echo "sign:$(grep ^CFBundleIdentifier= "$target/Contents/Info.plist")" >> "$CALLS"
      cp "$entitlements" "$target/entitlements.copy"
    elif [[ -n "$entitlements" ]]; then
      echo "sign-engine:$target" >> "$CALLS"
      touch "$target.signature"
      cp "$entitlements" "$target.entitlements.copy"
    fi
    ;;
  *) exit 2 ;;
esac
"""


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "calls.log"
        self.live_app = tmp_path / "Applications" / "Hearth.app"
        self.support = self.home / "Library/Application Support/Hearth"
        self.agent = self.home / "Library/LaunchAgents/com.hearth.daemon.plist"
        self.app = self.home / "Applications" / "Hearth Test.app"
        for d in (self.home, self.bin, self.live_app / "Contents", self.support, self.agent.parent):
            d.mkdir(parents=True)
        (self.live_app / "Contents/Info.plist").write_text("live")
        (self.support / ".env").write_text(f"HEARTH_TELEGRAM_BOT_TOKEN={SECRET}\n")
        self.agent.write_text("agent")
        fake = self.home / "fake-xcode/Xcode.app/Contents/Developer/usr/bin"
        fake.mkdir(parents=True)
        (fake / "xcodebuild").write_text("")
        (fake / "xcodebuild").chmod(0o755)
        self.origin, self.checkout = tmp_path / "origin", tmp_path / "checkout"
        self.env = {
            "HOME": str(self.home), "TMPDIR": str(tmp_path),
            "PATH": os.pathsep.join((str(self.bin), os.defpath)),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "HEARTH_REPO": str(self.checkout), "HEARTH_LIVE_APP": str(self.live_app),
            "PLISTBUDDY": str(self.bin / "PlistBuddy"), "CALLS": str(self.log),
            "RUNNING": str(tmp_path / "running"),
        }
        for name, body in {
            "PlistBuddy": PLISTBUDDY,
            "uname": '[ "$1" = -m ] && echo arm64 || echo Darwin',
            "id": 'case "$1" in -u) echo 501;; esac',
            "sysctl": 'echo "${FAKE_MEM:-51539607552}"',
            "sleep": "exit 0",
            # BSD `stat -f FORMAT PATH...` (GNU stat on Linux CI reads -f as a filesystem query): "path mode".
            "stat": 'shift 2; for f in "$@"; do echo "$f $(ls -ld "$f" | cut -c1-10)"; done',
            "pgrep": '[ -e "$RUNNING" ]',
            "launchctl": 'echo "launchctl $1" >> "$CALLS"; [ -n "$REGISTERED" ] && cat "$REGISTERED" && exit 0; exit "${LAUNCHCTL_FAIL:-113}"',
            "defaults": 'echo "defaults $*" >> "$CALLS"',
            "open": 'touch "$RUNNING"; [ -z "$MUTATE" ] || echo changed >> "$HOME/Library/Application Support/Hearth/.env"',
            "codesign": CODESIGN,
            "lipo": 'echo arm64 x86_64',
            "file": (
                'case "$2" in */hearth-nb/python-*/bin/python3*) '
                'arch="$(basename "$(dirname "$(dirname "$2")")")"; '
                'echo "Mach-O 64-bit executable ${arch#python-}" ;; '
                '*) exec /usr/bin/file "$@" ;; esac'
            ),
            "xcode-select": 'echo "${FAKE_DEVDIR:-$HOME/fake-xcode/Xcode.app/Contents/Developer}"',
            "ditto": 'cp -R "$1" "$2"',
            "xcodebuild": (
                'echo xcodebuild >> "$CALLS"\n'
                'for arg; do echo "build-arg:$arg" >> "$CALLS"; done\n'
                'while [ $# -gt 0 ]; do [ "$1" = -derivedDataPath ] && d="$2"; shift; done\n'
                'app="$d/Build/Products/Release/Hearth.app/Contents"\n'
                'mkdir -p "$app/Resources" "$app/MacOS"\n'
                'printf "CFBundleIdentifier=com.hearth.app\\nCFBundleExecutable=Hearth\\n" > "$app/Info.plist"\n'
                'git rev-parse HEAD > "$app/Resources/source-revision.txt"\n'
                'echo "${LAUNCHER_MARKER-hearth-side-by-side-isolated-launcher-v1}" > "$app/MacOS/Hearth"; chmod +x "$app/MacOS/Hearth"'
            ),
        }.items():
            self.tool(name, body)
        self.git("init", "-b", "main", str(self.origin), cwd=tmp_path)
        scripts = self.origin / "scripts"
        scripts.mkdir()
        (scripts / "package-bundled-daemon.sh").write_text(
            'echo package >> "$CALLS"\n'
            'for arch in arm64 x86_64; do\n'
            '  bin="$1/Contents/Resources/hearth-nb/python-$arch/bin"\n'
            '  mkdir -p "$bin"\n'
            '  echo synthetic-python > "$bin/python3.12"\n'
            '  chmod +x "$bin/python3.12"\n'
            '  ln -s python3.12 "$bin/python3"\n'
            'done\n'
        )
        (scripts / "codesign-hearth-app.sh").write_bytes(
            (ROOT / "scripts/codesign-hearth-app.sh").read_bytes()
        )
        (self.origin / "HearthApp" / "Hearth.xcodeproj").mkdir(parents=True)
        (self.origin / "HearthApp" / "Hearth.xcodeproj" / "project.pbxproj").write_text("x")
        self.commit("first")
        self.git("clone", str(self.origin), str(self.checkout), cwd=tmp_path)

    def tool(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)

    def after_staged_verification(self, command: str) -> None:
        with (self.bin / "codesign").open("a") as stub:
            stub.write(f'case "$target" in */.hearth-test-stage.*/*.app) {command} ;; esac\n')

    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True, timeout=20).stdout.strip()

    def commit(self, message: str) -> str:
        self.git("add", ".", cwd=self.origin)
        self.git("commit", "-q", "--allow-empty", "-m", message, cwd=self.origin)
        return self.git("rev-parse", "HEAD", cwd=self.origin)

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(SCRIPT), *args], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def live_files(self) -> dict[str, str]:
        roots = (self.live_app, self.support, self.agent.parent)
        return {str(p): p.read_text() for r in roots for p in r.rglob("*") if p.is_file()}


def _assert_signed_engine(rig: Rig) -> None:
    calls = rig.calls()
    outer_sign = calls.index(f"sign:CFBundleIdentifier={BUNDLE_ID}")
    for arch in ENGINE_ARCHES:
        python = (rig.app / ENGINE_ROOT / f"python-{arch}/bin/python3").resolve()
        assert python.with_name(f"{python.name}.signature").is_file()
        entitlements = python.with_name(f"{python.name}.entitlements.copy")
        assert plistlib.loads(entitlements.read_bytes()) == ENGINE_ENTITLEMENTS
        signs = [i for i, call in enumerate(calls)
                 if call.startswith("sign-engine:") and f"/python-{arch}/bin/" in call]
        assert signs and max(signs) < outer_sign


def test_install_stamps_distinct_identity_before_signing_and_leaves_live_hearth_alone(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    tip = rig.commit("second")
    live = rig.live_files()
    result = rig.run("--launch", MUTATE="")
    assert result.returncode == 0, result.stderr
    plist = (rig.app / "Contents/Info.plist").read_text()
    assert f"CFBundleIdentifier={BUNDLE_ID}" in plist and "HearthSideBySideTest=true" in plist
    assert (rig.app / "Contents/Resources/source-revision.txt").read_text().strip() == tip
    _assert_signed_engine(rig)
    calls = rig.calls()  # the id is stamped before signing, so the signature covers it
    assert "build-arg:SWIFT_ACTIVE_COMPILATION_CONDITIONS=HEARTH_SIDE_BY_SIDE_TEST" in calls
    assert calls.index("package") < calls.index(f"sign:CFBundleIdentifier={BUNDLE_ID}") < calls.index("verify-Hearth Test.app")
    assert {c for c in calls if c.startswith("launchctl")} == {"launchctl print"}  # read-only registration checks
    assert "HearthTestModel=qwen4:35b-a3b" in plist  # signed into the bundle, readable on a sandboxed first launch
    assert not any(c.startswith("defaults") for c in calls)
    assert "MATCH: installed revision is the remote main tip" in result.stdout
    assert "unchanged after install" in result.stdout and "unchanged after launch" in result.stdout
    assert rig.live_files() == live
    assert SECRET not in result.stdout + result.stderr
    assert not (rig.home / "Library/Application Support/Hearth Test").exists()  # the app creates it, not the installer


def test_changed_live_file_during_launch_fails_with_the_part_named_but_no_contents(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    result = rig.run("--launch", MUTATE="1")
    assert result.returncode != 0
    assert "live Hearth changed after launch: data" in result.stderr
    assert SECRET not in result.stdout + result.stderr


@pytest.mark.parametrize("phase", ["install", "launch"])
def test_snapshots_hash_the_contents_of_a_symlinked_live_data_root(tmp_path: Path, phase: str) -> None:
    rig = Rig(tmp_path)
    target = tmp_path / "relocated live data"
    rig.support.rename(target)
    rig.support.symlink_to(target, target_is_directory=True)
    assert rig.run().returncode == 0

    # Keep the root link unchanged and alter only a file at its target.
    mutate = 'echo changed >> "$TARGET/.env"'
    if phase == "install":
        rig.commit("main moved")
        rig.after_staged_verification(mutate)
    else:
        rig.tool("open", f'touch "$RUNNING"; {mutate}')
    args = ("--launch",) if phase == "launch" else ()
    result = rig.run(*args, TARGET=str(target))
    assert result.returncode != 0
    assert f"live Hearth changed after {phase}: data" in result.stderr
    assert SECRET not in result.stdout + result.stderr


@pytest.mark.parametrize("during_launch", [False, True])
def test_dangling_live_data_symlink_fails_the_snapshot(tmp_path: Path, during_launch: bool) -> None:
    rig = Rig(tmp_path)
    target = tmp_path / "relocated live data"
    rig.support.rename(target)
    rig.support.symlink_to(target, target_is_directory=True)
    if during_launch:
        rig.tool("open", 'touch "$RUNNING"; mv "$TARGET" "$TARGET.moved"')
        result = rig.run("--launch", TARGET=str(target))
    else:
        target.rename(tmp_path / "moved")
        result = rig.run()
        assert "xcodebuild" not in rig.calls()
        assert not rig.app.exists()
    phase = "after launch" if during_launch else "before install"
    assert result.returncode != 0
    assert f"cannot read the live Hearth data completely {phase}" in result.stderr


def test_launch_snapshot_resolves_the_live_data_root_again(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    original = tmp_path / "original data"
    relocated = tmp_path / "relocated data"
    relocated.mkdir()
    rig.support.rename(original)
    rig.support.symlink_to(original, target_is_directory=True)
    rig.tool("open", 'touch "$RUNNING"; unlink "$SUPPORT"; ln -s "$RELOCATED" "$SUPPORT"')
    result = rig.run("--launch", SUPPORT=str(rig.support), RELOCATED=str(relocated))
    assert result.returncode != 0
    assert "live Hearth changed after launch: data" in result.stderr
    assert (original / ".env").is_file()


def test_destination_and_memory_guards_refuse_before_any_change(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.app.mkdir(parents=True)
    (rig.app / "Contents").mkdir()
    (rig.app / "Contents/Info.plist").write_text("CFBundleIdentifier=com.example.other\n")
    other = rig.run()
    assert other.returncode != 0 and "not the Hearth test copy" in other.stderr
    assert (rig.app / "Contents/Info.plist").read_text() == "CFBundleIdentifier=com.example.other\n"

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (rig.app / "Contents/Info.plist").unlink()
    (rig.app / "Contents").rmdir()
    rig.app.rmdir()
    rig.app.parent.rmdir()
    rig.app.parent.symlink_to(elsewhere)
    linked = rig.run()
    assert linked.returncode != 0 and "symbolic links" in linked.stderr
    assert list(elsewhere.iterdir()) == []

    low = rig.run(FAKE_MEM="17179869184")
    assert low.returncode != 0 and "needs a 48 GB+ Mac" in low.stderr
    assert "invalid model name" in rig.run("--model", "bad name;rm").stderr
    assert "xcodebuild" not in rig.calls() and "defaults" not in " ".join(rig.calls())


def test_repeat_install_keeps_one_copy_and_a_running_app_blocks_replacement(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    first = rig.run()
    assert first.returncode == 0, first.stderr
    again = rig.run()
    assert again.returncode == 0 and "keeping the existing copy" in again.stdout
    assert rig.calls().count("xcodebuild") == 1
    other = rig.run("--model", "tiny:1b")  # a different model needs a new signed bundle
    assert other.returncode == 0, other.stderr
    assert "HearthTestModel=tiny:1b" in (rig.app / "Contents/Info.plist").read_text()
    assert "HearthTestModel=qwen4:35b-a3b" not in (rig.app / "Contents/Info.plist").read_text()
    assert rig.calls().count("xcodebuild") == 2

    tip = rig.commit("main moved")
    (tmp_path / "running").write_text("")
    blocked = rig.run()
    assert blocked.returncode != 0 and "is running" in blocked.stderr
    assert (rig.app / "Contents/Resources/source-revision.txt").read_text().strip() != tip
    (tmp_path / "running").unlink()
    newer = rig.run()
    assert newer.returncode == 0, newer.stderr
    assert (rig.app / "Contents/Resources/source-revision.txt").read_text().strip() == tip
    assert rig.calls().count("xcodebuild") == 3
    assert sorted(p.name for p in rig.app.parent.iterdir()) == ["Hearth Test.app"]


@pytest.mark.parametrize(
    ("change", "command", "message"),
    [
        ("running", 'touch "$RUNNING"', "is running"),
        ("identity", 'echo CFBundleIdentifier=com.example.other > "$DEST/Contents/Info.plist"',
         "not the Hearth test copy"),
        ("app-link", 'mv "$DEST" "$MOVED"; ln -s "$MOVED" "$DEST"', "symbolic links"),
        ("parent-link", 'mv "$HOME/Applications" "$MOVED"; ln -s "$MOVED" "$HOME/Applications"',
         "symbolic links"),
    ],
)
def test_replacement_rechecks_guards_after_staging(tmp_path: Path, change: str, command: str, message: str) -> None:
    rig = Rig(tmp_path)
    assert rig.run().returncode == 0
    stamp = "Contents/Resources/source-revision.txt"
    old_revision = (rig.app / stamp).read_text()
    rig.commit("main moved")
    rig.after_staged_verification(command)
    moved = tmp_path / "moved"
    result = rig.run(DEST=str(rig.app), MOVED=str(moved))
    assert result.returncode != 0 and message in result.stderr
    assert (rig.app / stamp).read_text() == old_revision
    if change == "identity":
        assert (rig.app / "Contents/Info.plist").read_text() == "CFBundleIdentifier=com.example.other\n"
    elif change == "app-link":
        assert rig.app.is_symlink() and (moved / stamp).read_text() == old_revision
    elif change == "parent-link":
        assert rig.app.parent.is_symlink()


def test_bad_revision_stamp_keeps_the_existing_install(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    assert rig.run().returncode == 0
    old = (rig.app / "Contents/Resources/source-revision.txt").read_text()
    rig.commit("main moved")
    stamp_less = ("echo xcodebuild >> \"$CALLS\"\nwhile [ $# -gt 0 ]; do [ \"$1\" = -derivedDataPath ] && d=\"$2\"; shift; done\n"
                  'app="$d/Build/Products/Release/Hearth.app/Contents"; mkdir -p "$app/Resources" "$app/MacOS"\n'
                  'printf "CFBundleIdentifier=com.hearth.app\\nCFBundleExecutable=Hearth\\n" > "$app/Info.plist"; : > "$app/Resources/source-revision.txt"\n'
                  'echo hearth-side-by-side-isolated-launcher-v1 > "$app/MacOS/Hearth"; chmod +x "$app/MacOS/Hearth"')
    rig.tool("xcodebuild", stamp_less)
    result = rig.run()
    assert result.returncode != 0 and "existing install kept" in result.stderr
    assert (rig.app / "Contents/Resources/source-revision.txt").read_text() == old
    assert sorted(p.name for p in rig.app.parent.iterdir()) == ["Hearth Test.app"]


def test_swapped_launch_agent_arguments_count_as_a_registration_change(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    registered = tmp_path / "registered"
    registered.write_text("\tlabel = com.hearth.nb\n\targuments = {\n\t\t/bin/a\n\t\t--b\n\t}\n")
    rig.tool("open", 'touch "$RUNNING"; printf "\\tlabel = com.hearth.nb\\n\\targuments = {\\n\\t\\t--b\\n\\t\\t/bin/a\\n\\t}\\n" > "$REGISTERED"')
    result = rig.run("--launch", REGISTERED=str(registered))
    assert result.returncode != 0 and "changed after launch: registration" in result.stderr


def test_unreadable_live_file_fails_the_snapshot(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    secret = rig.support / ".env"
    secret.chmod(0)
    try:
        result = rig.run()
    finally:
        secret.chmod(0o600)
    assert result.returncode != 0 and "cannot read the live Hearth data" in result.stderr
    assert not rig.app.exists()


def test_commit_without_the_isolated_launcher_installs_nothing(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    result = rig.run(LAUNCHER_MARKER="")
    assert result.returncode != 0 and "not the isolated test launcher" in result.stderr
    assert not rig.app.exists() and "package" not in rig.calls()
    assert not any("defaults" in c for c in rig.calls())


def test_reuse_rechecks_launcher_marker_before_keeping_a_copy(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    assert rig.run().returncode == 0
    (rig.app / "Contents/MacOS/Hearth").write_text("production entry point\n")
    again = rig.run()
    assert again.returncode != 0 and "no isolated test launcher" in again.stderr


@pytest.mark.parametrize("phase", ["staged", "reused"])
@pytest.mark.parametrize(
    "damage", ["absent", "missing-sandbox", "missing-network", "disabled", "integer", "extra", "malformed", "duplicate"]
)
def test_installer_requires_exact_launcher_entitlements(tmp_path: Path, phase: str, damage: str) -> None:
    rig = Rig(tmp_path)
    initial = rig.run()
    assert initial.returncode == 0, initial.stderr
    assert plistlib.loads((rig.app / "entitlements.copy").read_bytes()) == LAUNCHER_ENTITLEMENTS
    revision = rig.app / "Contents/Resources/source-revision.txt"
    old_revision = revision.read_bytes()
    entitlements = LAUNCHER_ENTITLEMENTS.copy()
    if damage.startswith("missing-"):
        key = "app-sandbox" if damage == "missing-sandbox" else "network.client"
        del entitlements[f"com.apple.security.{key}"]
    elif damage in {"disabled", "integer"}:
        entitlements["com.apple.security.network.client"] = False if damage == "disabled" else 1
    elif damage == "extra":
        entitlements["com.apple.security.personal-information.calendars"] = True
    payload = plistlib.dumps(entitlements)
    if damage == "absent":
        payload = b""
    elif damage == "malformed":
        payload = payload.removesuffix(b"</plist>\n")
    elif damage == "duplicate":
        payload = payload.replace(b"</dict>", b"<key>com.apple.security.app-sandbox</key><true/></dict>")

    if phase == "staged":
        rig.commit("new revision")
        fixture = tmp_path / "launcher-entitlements.xml"
        fixture.write_bytes(payload)
        rig.tool("ditto", 'cp -R "$1" "$2" && cp "$FIXTURE" "$2/entitlements.x86_64.copy"')
        result = rig.run("--launch", FIXTURE=str(fixture))
        expected_copy = "staged bundle"
    else:
        (rig.app / "entitlements.arm64.copy").write_bytes(payload)
        result = rig.run("--launch")
        expected_copy = "installed Hearth Test.app"

    assert result.returncode != 0, result.stdout
    assert f"{expected_copy} has invalid launcher entitlements" in result.stderr
    assert revision.read_bytes() == old_revision
    assert not Path(rig.env["RUNNING"]).exists()


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("missing", "missing or outside the bundle"),
        ("external", "missing or outside the bundle"),
        ("signature", "failed signature verification"),
        ("inheritance", "lacks sandbox inheritance entitlements"),
        ("sandbox", "lacks sandbox inheritance entitlements"),
    ],
)
def test_reuse_refuses_invalid_engine_executable(
    tmp_path: Path, damage: str, message: str
) -> None:
    rig = Rig(tmp_path)
    first = rig.run()
    assert first.returncode == 0, first.stderr
    stamp = rig.app / "Contents/Resources/source-revision.txt"
    before = stamp.read_bytes()
    live = rig.live_files()
    entry = rig.app / ENGINE_ROOT / "python-x86_64/bin/python3"
    python = entry.resolve()
    if damage == "missing":
        python.unlink()
    elif damage == "external":
        outside = tmp_path / "python3"
        outside.write_bytes(python.read_bytes())
        outside.chmod(0o755)
        entry.unlink()
        entry.symlink_to(outside)
    elif damage == "signature":
        python.with_name(f"{python.name}.signature").unlink(missing_ok=True)
    else:
        entitlements = dict(ENGINE_ENTITLEMENTS)
        key = ("com.apple.security.inherit" if damage == "inheritance"
               else "com.apple.security.app-sandbox")
        entitlements[key] = False
        python.with_name(f"{python.name}.entitlements.copy").write_bytes(plistlib.dumps(entitlements))
    result = rig.run("--launch")
    assert result.returncode != 0
    assert "x86_64" in result.stderr and message in result.stderr
    assert not Path(rig.env["RUNNING"]).exists()
    assert stamp.read_bytes() == before
    assert rig.live_files() == live


def test_staging_checks_engine_signature_before_replacing_test_copy(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    first = rig.run()
    assert first.returncode == 0, first.stderr
    stamp = rig.app / "Contents/Resources/source-revision.txt"
    before = stamp.read_bytes()
    live = rig.live_files()
    rig.commit("main moved")
    rig.tool("ditto", r'''cp -R "$1" "$2" || exit
rm -f "$2/Contents/Resources/hearth-nb/python-arm64/bin/python3.12.signature"
''')
    result = rig.run()
    assert result.returncode != 0
    assert "staged bundle" in result.stderr and "arm64 failed signature verification" in result.stderr
    assert stamp.read_bytes() == before
    assert rig.live_files() == live


def test_staging_never_deletes_a_neighbouring_directory(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    neighbour = rig.app.parent / "Hearth Test.app.new"
    neighbour.mkdir(parents=True)
    (neighbour / "keep.txt").write_text("mine")
    assert rig.run().returncode == 0
    assert (neighbour / "keep.txt").read_text() == "mine"
    assert sorted(p.name for p in rig.app.parent.iterdir()) == ["Hearth Test.app", "Hearth Test.app.new"]


def test_live_check_sees_log_contents_and_the_current_job_but_ignores_counters(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    (rig.support / "logs").mkdir()
    (rig.support / "logs" / "daemon.log").write_text("one\n")
    registered = tmp_path / "registered"
    registered.write_text("\tlabel = com.hearth.nb\n\tpid = 1\n\truns = 1\n")
    assert rig.run("--launch", REGISTERED=str(registered)).returncode == 0
    # A pid or run-count change is not a registration change; a different program is.
    rig.tool("open", 'touch "$RUNNING"; printf "\\tlabel = com.hearth.nb\\n\\tpid = 2\\n\\truns = 9\\n" > "$REGISTERED"')
    assert rig.run("--launch", REGISTERED=str(registered)).returncode == 0
    rig.tool("open", 'touch "$RUNNING"; printf "\\tlabel = com.hearth.nb\\n\\tprogram = /elsewhere\\n" > "$REGISTERED"')
    moved = rig.run("--launch", REGISTERED=str(registered))
    assert moved.returncode != 0 and "changed after launch: registration" in moved.stderr
    # Same size and name as before, so only the contents of a log reveal the change.
    rig.tool("open", 'touch "$RUNNING"; printf "two\\n" > "$HOME/Library/Application Support/Hearth/logs/daemon.log"')
    logged = rig.run("--launch", REGISTERED=str(registered))
    assert logged.returncode != 0 and "changed after launch: data" in logged.stderr
    assert "two" not in logged.stdout + logged.stderr


def test_launchctl_read_error_is_not_treated_as_an_unregistered_job(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    result = rig.run(LAUNCHCTL_FAIL="5")
    assert result.returncode != 0 and "cannot read the live Hearth registration" in result.stderr
    assert not rig.app.exists()


def test_unreadable_agent_plist_fails_instead_of_reading_as_absent(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.agent.chmod(0)
    try:
        result = rig.run()
    finally:
        rig.agent.chmod(0o600)
    assert result.returncode != 0 and "cannot read the live Hearth agents" in result.stderr
    assert not rig.app.exists()


def test_reloaded_job_with_new_environment_is_a_change_without_printing_values(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    registered = tmp_path / "registered"
    registered.write_text("\tlabel = com.hearth.nb\n\tenvironment = {\n\t\tTOKEN => one-synthetic\n\t}\n")
    rig.tool("open", 'touch "$RUNNING"; printf "\\tlabel = com.hearth.nb\\n\\tenvironment = {\\n\\t\\tTOKEN => two-synthetic\\n\\t}\\n" > "$REGISTERED"')
    result = rig.run("--launch", REGISTERED=str(registered))
    assert result.returncode != 0 and "changed after launch: registration" in result.stderr
    assert "synthetic" not in result.stdout + result.stderr


VOLATILE = ("logs/hearth-daemon.stderr.log", "data/launchd-snapshot-history.json", "data/runtime-status.json")


def _seed_live_support(rig: Rig) -> None:
    for rel in VOLATILE:
        path = rig.support / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("before\n")
    (rig.support / "data" / "hearth.db").write_text("db-before")
    (rig.support / "install-receipt.json").write_text("{}")
    (rig.support / "logs" / "daemon.log").write_text("one\n")


def _rewrite_during_launch(rig: Rig, command: str) -> None:
    rig.tool("open", f'touch "$RUNNING"; {command}')


@pytest.mark.parametrize("rel", VOLATILE)
def test_daemon_written_files_may_change_contents_but_not_mode_or_existence(tmp_path: Path, rel: str) -> None:
    rig = Rig(tmp_path)
    _seed_live_support(rig)
    target = rig.support / rel
    _rewrite_during_launch(rig, f'printf "after-volatile-change\\n" > "$HOME/Library/Application Support/Hearth/{rel}"')
    ok = rig.run("--launch")
    assert ok.returncode == 0, ok.stderr
    assert "unchanged after launch" in ok.stdout

    _rewrite_during_launch(rig, f'chmod 600 "$HOME/Library/Application Support/Hearth/{rel}"')
    target.chmod(0o644)
    mode = rig.run("--launch")
    assert mode.returncode != 0 and "changed after launch: data" in mode.stderr
    assert f"data: {rel}" in mode.stderr

    target.chmod(0o644)
    _rewrite_during_launch(rig, f'rm "$HOME/Library/Application Support/Hearth/{rel}"')
    gone = rig.run("--launch")
    assert gone.returncode != 0 and f"data: {rel}" in gone.stderr


@pytest.mark.parametrize("rel", [".env", "data/hearth.db", "install-receipt.json", "logs/daemon.log", "logs/hearth-daemon.stdout.log"])
def test_protected_live_files_and_other_logs_still_count_content_changes(tmp_path: Path, rel: str) -> None:
    rig = Rig(tmp_path)
    _seed_live_support(rig)
    (rig.support / "logs" / "hearth-daemon.stdout.log").write_text("out\n")
    _rewrite_during_launch(rig, f'printf "protected-change-marker\\n" > "$HOME/Library/Application Support/Hearth/{rel}"')
    result = rig.run("--launch")
    assert result.returncode != 0 and "changed after launch: data" in result.stderr
    assert f"data: {rel}" in result.stderr
    assert "protected-change-marker" not in result.stdout + result.stderr
    assert SECRET not in result.stdout + result.stderr


def test_mismatch_lists_only_changed_relative_paths(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    _seed_live_support(rig)
    _rewrite_during_launch(
        rig,
        'printf "protected-change-marker\\n" >> "$HOME/Library/Application Support/Hearth/.env"; '
        'printf "volatile\\n" >> "$HOME/Library/Application Support/Hearth/logs/hearth-daemon.stderr.log"',
    )
    result = rig.run("--launch")
    assert result.returncode != 0
    listed = [line for line in result.stderr.splitlines() if line.startswith("  ")]
    assert listed == ["  data: .env"]
    assert "protected-change-marker" not in result.stderr and SECRET not in result.stderr


def test_unreadable_live_directory_fails_the_snapshot(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    hidden = rig.support / "data" / "locked"
    hidden.mkdir(parents=True)
    (hidden / "inside.txt").write_text("x")
    hidden.chmod(0)
    try:
        result = rig.run()
    finally:
        hidden.chmod(0o755)
    if os.geteuid() == 0:
        pytest.skip("root can read mode 000 directories")
    assert result.returncode != 0 and "cannot read the live Hearth data" in result.stderr
    assert not rig.app.exists()


def test_symlink_inside_live_data_fails_closed_without_printing_its_target(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    link = rig.support / "data-link"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to("first\nnot-a-path-line")
    result = rig.run("--launch")
    assert result.returncode != 0 and "cannot read the live Hearth data" in result.stderr
    assert "not-a-path-line" not in result.stdout + result.stderr
    assert not rig.app.exists()


def test_venv_python_symlinks_do_not_fail_the_snapshot(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    for rel in ("venv/bin", "venv-nb/bin"):
        (rig.support / rel).mkdir(parents=True)
        (rig.support / rel / "python3").symlink_to("python3.13")
        (rig.support / rel / "python3.13").symlink_to(tmp_path / "outside-python")
    assert rig.run("--launch").returncode == 0
    _rewrite_during_launch(rig, 'ln -sfn python3.14 "$HOME/Library/Application Support/Hearth/venv/bin/python3"')
    changed = rig.run("--launch")
    assert changed.returncode != 0 and "data: venv/bin/python3" in changed.stderr


@pytest.mark.parametrize("rel", [".env", "data/hearth.db", "install-receipt.json"])
def test_protected_live_file_replaced_by_a_symlink_fails_closed(tmp_path: Path, rel: str) -> None:
    rig = Rig(tmp_path)
    _seed_live_support(rig)
    target = rig.support / rel
    target.unlink()
    target.symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere").write_text("elsewhere-contents")
    result = rig.run()
    assert result.returncode != 0 and "cannot read the live Hearth data" in result.stderr
    assert "elsewhere-contents" not in result.stdout + result.stderr


def test_symlinked_data_directory_fails_closed(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    real = tmp_path / "real-data"
    real.mkdir()
    (rig.support / "data").symlink_to(real, target_is_directory=True)
    result = rig.run()
    assert result.returncode != 0 and "cannot read the live Hearth data" in result.stderr


def test_newline_in_the_resolved_support_root_is_not_printed(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    first = tmp_path / "root-one"
    second = tmp_path / "root-two\nnot-a-path-line"
    rig.support.rename(first)
    second.mkdir()
    (second / ".env").write_text("same\n")
    (first / ".env").write_text("same\n")
    rig.support.symlink_to(first, target_is_directory=True)
    rig.tool("open", 'touch "$RUNNING"; unlink "$SUPPORT"; ln -s "$RELOCATED" "$SUPPORT"')
    result = rig.run("--launch", SUPPORT=str(rig.support), RELOCATED=str(second))
    assert result.returncode != 0 and "changed after launch: data" in result.stderr
    assert "not-a-path-line" not in result.stdout + result.stderr


def _artifact_rig(
    tmp_path: Path, runs: list[tuple[int, str]], *, artifact_head: str | None = None
) -> Rig:
    rig = Rig(tmp_path)
    rig.tool("xcode-select", "echo /Library/Developer/CommandLineTools")
    rig.env["HEARTH_XCODE_APP"] = str(tmp_path / "no-xcode")
    built = tmp_path / "artifact-src" / "Hearth.app" / "Contents"
    (built / "MacOS").mkdir(parents=True)
    (built / "Resources").mkdir()
    (built / "Info.plist").write_text("CFBundleExecutable=Hearth\n")
    (built / "MacOS" / "Hearth").write_text("hearth-side-by-side-isolated-launcher-v1\n")
    (built / "MacOS" / "Hearth").chmod(0o755)
    for arch in ENGINE_ARCHES:
        interpreter = built / "Resources/hearth-nb" / f"python-{arch}/bin/python3"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text("synthetic-python")
    tip = rig.git("rev-parse", "main", cwd=rig.origin)
    (built / "Resources/source-revision.txt").write_text(tip + "\n")
    rig.env.update(
        PYBIN=sys.executable,
        ARTSRC=str(built.parent.parent),
        BUILD_RUNS=json.dumps([
            {"databaseId": run_id, "headSha": artifact_head or tip, "conclusion": conclusion}
            for run_id, conclusion in runs
        ]),
    )
    rig.tool("gh", r'''
exec "$PYBIN" - "$@" <<'PYTHON'
import json
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
with Path(os.environ["CALLS"]).open("a") as log:
    log.write("gh " + " ".join(args) + "\n")

def option(name, default=None):
    return args[args.index(name) + 1] if name in args else default

if args[:2] == ["run", "list"]:
    runs = json.loads(os.environ["BUILD_RUNS"])
    commit = option("--commit")
    status = option("--status")
    matches = [
        run for run in runs
        if (commit is None or run["headSha"] == commit)
        and (status is None or run["conclusion"] == status)
    ][:int(option("--limit", "20"))]
    query = option("--jq")
    if query is None:
        print(json.dumps(matches))
    else:
        sys.exit(subprocess.run(["jq", "-r", query], input=json.dumps(matches), text=True).returncode)
elif args[:2] == ["run", "download"]:
    dest = Path(option("--dir"))
    dest.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "-m", "zipfile", "-c", str(dest / "Hearth-side-by-side.zip"), "Hearth.app"],
        cwd=os.environ["ARTSRC"], check=True,
    )
else:
    sys.exit("unsupported fake gh command")
PYTHON
''')
    rig.tool("ditto", '[ "$1" = -x ] && { mkdir -p "$4"; "$PYBIN" -m zipfile -e "$3" "$4"; chmod +x "$4/Hearth.app/Contents/MacOS/Hearth" "$4/Hearth.app/Contents/Resources/hearth-nb/"python-*/bin/python3; exit; }; cp -R "$1" "$2"')
    return rig


def test_without_xcode_the_installer_uses_the_matching_successful_artifact(tmp_path: Path) -> None:
    # Fill the listing window with newer failures at the same commit.
    runs = [(run_id, "failure") for run_id in range(4262, 4242, -1)] + [(4242, "success")]
    rig = _artifact_rig(tmp_path, runs)
    tip = rig.git("rev-parse", "main", cwd=rig.origin)
    result = rig.run("--launch")
    assert result.returncode == 0, result.stderr
    _assert_signed_engine(rig)
    assert "package" not in rig.calls()
    assert "xcodebuild" not in rig.calls()
    gh = [c for c in rig.calls() if c.startswith("gh ")]
    assert any("--repo github.com/davidsods/hearth" in c and "--commit " + tip in c and "side-by-side-test-build.yml" in c for c in gh)
    downloads = [call for call in gh if call.startswith("gh run download ")]
    assert downloads and all(
        call.startswith("gh run download 4242 ") and "Hearth-side-by-side-" + tip in call
        for call in downloads
    )
    assert (rig.app / "Contents/Resources/source-revision.txt").read_text().strip() == tip
    plist = (rig.app / "Contents/Info.plist").read_text()
    assert f"CFBundleIdentifier={BUNDLE_ID}" in plist and "HearthSideBySideTest=true" in plist


@pytest.mark.parametrize(
    ("conclusion", "artifact_head"),
    [("success", "0" * 40), ("failure", None)],
    ids=["different-commit", "failed-only-at-requested-commit"],
)
def test_without_xcode_no_successful_artifact_for_the_requested_commit_is_refused(
    tmp_path: Path, conclusion: str, artifact_head: str | None
) -> None:
    rig = _artifact_rig(tmp_path, [(4243, conclusion)], artifact_head=artifact_head)
    result = rig.run()
    assert result.returncode != 0 and "no successful side-by-side-test-build run" in result.stderr
    assert not rig.app.exists()
    assert not any(c.startswith("gh run download") for c in rig.calls())


def test_failed_final_move_keeps_the_previous_test_copy(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    assert rig.run().returncode == 0
    before = (rig.app / "Contents/Resources/source-revision.txt").read_text()
    rig.commit("main moved")
    real_python = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else "python3"
    rig.tool("python3", '''if [ "D1" = -c ] && [[ "D2" == *os.rename* ]]; then
  case "D3" in */.hearth-test-stage.*/*) echo rename-failed >> "DCALLS"; exit 1 ;; esac
fi
exec REALPY "$@"'''.replace("D1", chr(36) + "1").replace("D2", chr(36) + "2").replace("D3", chr(36) + "3").replace("DCALLS", chr(36) + "CALLS").replace("REALPY", real_python))
    result = rig.run()
    assert result.returncode != 0 and "previous copy restored" in result.stderr
    assert any(c == "rename-failed" for c in rig.calls())
    assert (rig.app / "Contents/Resources/source-revision.txt").read_text() == before
    assert not list(rig.app.parent.glob(".hearth-test-previous.*"))


def test_python_named_directory_symlink_outside_venv_bin_fails_closed(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    target = tmp_path / "elsewhere-lib"
    target.mkdir()
    (rig.support / "venv" / "lib").mkdir(parents=True)
    (rig.support / "venv" / "lib" / "python3.13").symlink_to(target, target_is_directory=True)
    result = rig.run()
    assert result.returncode != 0 and "cannot read the live Hearth data" in result.stderr
    assert not rig.app.exists()
