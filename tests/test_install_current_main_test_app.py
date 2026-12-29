"""Run the current-main test installer against a local origin and stub Mac tools."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install-current-main-test-app.sh"


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "calls.log"
        self.home.mkdir()
        self.bin.mkdir()
        self.origin = tmp_path / "origin"
        self.checkout = tmp_path / "checkout"
        self.env = {
            "HOME": str(self.home),
            "TMPDIR": str(tmp_path),
            "PATH": os.pathsep.join((str(self.bin), os.defpath)),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "HEARTH_REPO": str(self.checkout),
            "CALLS": str(self.log),
            "FAKE_USER": "hearthtest",
            "FAKE_GROUPS": "staff",
        }
        for name, body in {
            "uname": '[ "$1" = -m ] && echo arm64 || echo Darwin',
            "id": 'case "$1" in -un) echo "$FAKE_USER";; -u) echo 501;; -Gn) echo "$FAKE_GROUPS";; esac',
            "sysctl": "echo 51539607552",
            "pgrep": "exit 1",
            "launchctl": 'echo "launchctl $*" >> "$CALLS"',
            "codesign": (
                '[ "$#" = 4 ] && [ "$1 $2 $3" = "--verify --deep --strict" ] || exit 2\n'
                '[ -x "$4/Contents/MacOS/Hearth" ] || exit 3\n'
                'if [[ "$4" == "$HOME/Applications/Hearth Test.app" ]]; then\n'
                '  echo verify-installed >> "$CALLS"\n'
                '  exit "${INSTALLED_SIGNATURE_STATUS:-0}"\n'
                'fi\n'
                'echo verify-built >> "$CALLS"'
            ),
            "ditto": 'cp -R "$1" "$2"',
            "xcodebuild": (
                'echo "xcodebuild" >> "$CALLS"\n'
                'while [ $# -gt 0 ]; do [ "$1" = -derivedDataPath ] && d="$2"; shift; done\n'
                'app="$d/Build/Products/Release/Hearth.app/Contents"\n'
                'mkdir -p "$app/Resources" "$app/MacOS"\n'
                'git rev-parse HEAD > "$app/Resources/source-revision.txt"\n'
                'touch "$app/MacOS/Hearth"; chmod +x "$app/MacOS/Hearth"'
            ),
        }.items():
            self.tool(name, body)
        self.git("init", "-b", "main", str(self.origin), cwd=tmp_path)
        for name in ("package-bundled-daemon.sh", "codesign-hearth-app.sh"):
            stub = self.origin / "scripts" / name
            stub.parent.mkdir(exist_ok=True)
            stub.write_text(f'echo "{name}" >> "$CALLS"\n')
        (self.origin / "HearthApp" / "Hearth.xcodeproj").mkdir(parents=True)
        (self.origin / "HearthApp" / "Hearth.xcodeproj" / "project.pbxproj").write_text("x")
        self.commit("first")
        self.git("clone", str(self.origin), str(self.checkout), cwd=tmp_path)

    def tool(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)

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
        return self.log.read_text().split() if self.log.exists() else []


def test_other_account_is_refused_before_any_change(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.commit("main moved")  # a fetch from the wrong account would pick this up
    before = rig.git("rev-parse", "origin/main", cwd=rig.checkout)
    result = rig.run(FAKE_USER="someone")
    assert result.returncode != 0 and "dedicated test account" in result.stderr
    admin = rig.run(FAKE_GROUPS="staff admin")
    assert admin.returncode != 0 and "standard" in admin.stderr
    assert not (rig.home / "Applications").exists()
    assert not (rig.home / "Library").exists()
    assert rig.calls() == []
    assert rig.git("rev-parse", "origin/main", cwd=rig.checkout) == before
    assert not (rig.checkout / ".git" / "FETCH_HEAD").exists()


def assert_secret_is_private(
    tmp_path: Path, env_file: Path, value: str, result: subprocess.CompletedProcess[str]
) -> None:
    assert value not in result.stdout
    assert value not in result.stderr
    holders = [f for f in tmp_path.rglob("*") if f.is_file() and value.encode() in f.read_bytes()]
    assert holders == [env_file]


def test_install_reports_match_and_rerun_keeps_one_copy_and_data(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    tip = rig.commit("second")
    env_file = rig.home / "Library/Application Support/Hearth/.env"
    env_file.parent.mkdir(parents=True)
    value = "synthetic-secret-value"
    secret = f"HEARTH_TELEGRAM_BOT_TOKEN={value}"
    env_file.write_text(secret)  # no trailing newline, as a hand-edited file may be
    inode = env_file.stat().st_ino
    first = rig.run()
    assert first.returncode == 0, first.stderr
    assert_secret_is_private(tmp_path, env_file, value, first)
    assert env_file.stat().st_ino == inode  # edited in place, never copied and renamed
    assert rig.calls() == [
        "xcodebuild", "package-bundled-daemon.sh", "codesign-hearth-app.sh",
        "verify-built", "verify-installed",
    ]
    app = rig.home / "Applications" / "Hearth Test.app"
    assert (app / "Contents/Resources/source-revision.txt").read_text().strip() == tip
    assert "MATCH: installed revision is the remote main tip" in first.stdout
    assert env_file.read_text() == f"{secret}\nHEARTH_OLLAMA_MODEL=qwen4:35b-a3b\n"

    synthetic = env_file.parent / "synthetic-chat.txt"
    synthetic.write_text("hello")
    env_file.write_text(env_file.read_text() + "OTHER=keep\n")
    second = rig.run()
    assert second.returncode == 0, second.stderr
    assert_secret_is_private(tmp_path, env_file, value, second)
    assert rig.calls().count("xcodebuild") == 1
    assert synthetic.read_text() == "hello" and "OTHER=keep" in env_file.read_text()
    assert sorted(p.name for p in (rig.home / "Applications").iterdir()) == ["Hearth Test.app"]

    chosen = rig.run("--model", "nanbeige/Nanbeige4.3-3B:q6_k")
    assert chosen.returncode == 0, chosen.stderr
    assert_secret_is_private(tmp_path, env_file, value, chosen)
    assert env_file.stat().st_ino == inode
    lines = env_file.read_text().splitlines()
    assert lines[-1] == "HEARTH_OLLAMA_MODEL=nanbeige/Nanbeige4.3-3B:q6_k"
    assert lines.count(secret) == 1
    again = rig.run("--model", "nanbeige/Nanbeige4.3-3B:q6_k")
    assert again.returncode == 0, again.stderr
    assert_secret_is_private(tmp_path, env_file, value, again)
    assert env_file.read_text().splitlines() == lines
    assert not any(c.startswith("launchctl") for c in rig.calls())
    assert not (rig.home / "Applications" / "Hearth Test.app.new").exists()


def test_running_copy_at_main_is_verified_and_outdated_copy_is_kept(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    tip = rig.commit("install this revision")
    first = rig.run()
    assert first.returncode == 0, first.stderr
    app = rig.home / "Applications" / "Hearth Test.app"
    revision = app / "Contents/Resources/source-revision.txt"
    rig.tool("pgrep", '[[ "$*" == "-f $HOME/Applications/Hearth Test.app/Contents/MacOS/" ]]')

    # Force the next run to fetch again to identify the running copy as current.
    rig.git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=rig.checkout)
    same = rig.run()
    assert same.returncode == 0, same.stderr
    assert rig.git("rev-parse", "origin/main", cwd=rig.checkout) == tip
    assert f"Installed revision: {tip}" in same.stdout
    assert "Hearth Test.app is running; verified its installed bundle" in same.stdout
    assert "MATCH: installed revision is the remote main tip" in same.stdout
    assert rig.calls().count("xcodebuild") == 1
    assert rig.calls().count("verify-installed") == 2

    invalid = rig.run(INSTALLED_SIGNATURE_STATUS="1")
    assert invalid.returncode != 0
    assert "MATCH:" not in invalid.stdout

    newer = rig.commit("main moved")
    refused = rig.run()
    assert refused.returncode != 0
    assert "is running; quit it first to replace it" in refused.stderr
    assert rig.git("rev-parse", "origin/main", cwd=rig.checkout) == newer
    assert revision.read_text().strip() == tip
    assert rig.calls().count("xcodebuild") == 1


def test_stale_main_is_reported_after_remote_moves(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tool("xcodebuild", rig_xcodebuild_that_moves_origin(rig))
    result = rig.run()
    assert result.returncode == 0, result.stderr
    assert "STALE: remote main is now" in result.stdout


def rig_xcodebuild_that_moves_origin(rig: Rig) -> str:
    return (
        'while [ $# -gt 0 ]; do [ "$1" = -derivedDataPath ] && d="$2"; shift; done\n'
        'app="$d/Build/Products/Release/Hearth.app/Contents"\n'
        'mkdir -p "$app/Resources" "$app/MacOS"\n'
        'git rev-parse HEAD > "$app/Resources/source-revision.txt"\n'
        'touch "$app/MacOS/Hearth"; chmod +x "$app/MacOS/Hearth"\n'
        f'git -C "{rig.origin}" commit -q --allow-empty -m moved'
    )


def test_narrowed_fetch_refspec_updates_stale_origin_main(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    stale = rig.git("rev-parse", "origin/main", cwd=rig.checkout)
    tip = rig.commit("main moved")
    assert stale != tip
    # A narrowed fetch refspec does not update origin/main for "git fetch origin main".
    rig.git("config", "remote.origin.fetch", "+refs/heads/release:refs/remotes/origin/release", cwd=rig.checkout)
    rig.git("update-ref", "refs/remotes/origin/main", stale, cwd=rig.checkout)
    assert rig.git("rev-parse", "origin/main", cwd=rig.checkout) == stale

    result = rig.run()
    assert result.returncode == 0, result.stderr
    assert rig.git("rev-parse", "origin/main", cwd=rig.checkout) == tip
    app = rig.home / "Applications" / "Hearth Test.app"
    assert (app / "Contents/Resources/source-revision.txt").read_text().strip() == tip
    assert f"Commit {tip}" in result.stdout
    assert "MATCH: installed revision is the remote main tip" in result.stdout
