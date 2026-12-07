"""Application Support .env must not steer the hearth-nb cutover decision."""

from __future__ import annotations

import os
import stat
import subprocess
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "scripts/lib/hearth-nb-cutover-env.sh"


def test_dotenv_path_and_cutover_overrides_are_ignored(tmp_path: Path) -> None:
    env_file = tmp_path / "app.env"
    env_file.write_text(
        "\n".join(
            [
                "HEARTH_NB_CUTOVER=1",
                "HEARTH_NB_TEST_DAEMON=1",
                "PATH=/evil/bin",
                "PYTHONPATH=/evil/py",
                "HOME=/evil/home",
                "DYLD_INSERT_LIBRARIES=/evil/lib.dylib",
                "DYLD_FRAMEWORK_PATH=/evil/frameworks",
                "HEARTH_OLLAMA_MODEL=llama-test",
                "HEARTH_LAUNCH_AGENT_LABEL=com.hearth.nb",
                "HEARTH_NB_PRODUCTION_TOKEN=1",
                "HEARTH_ALLOWED_TEST_BOT_IDS=999:not_a_test_bot",
                "",
            ]
        ),
        encoding="utf-8",
    )
    script = f"""
set -euo pipefail
source "{LIB}"
export PATH="/usr/bin:/bin"
export PYTHONPATH="/real/py"
export HOME="/real/home"
export DYLD_INSERT_LIBRARIES="/real/lib.dylib"
export HEARTH_LAUNCH_AGENT_LABEL="com.hearth.nb-test"
export HEARTH_ALLOWED_TEST_BOT_IDS="222:hearth_test_davidsods_bot"
unset DYLD_FRAMEWORK_PATH
unset HEARTH_NB_PRODUCTION_TOKEN
hearth_nb_source_dotenv_for_cutover "{env_file}"
printf 'PATH=%s\\n' "$PATH"
printf 'PYTHONPATH=%s\\n' "$PYTHONPATH"
printf 'HOME=%s\\n' "$HOME"
printf 'DYLD=%s\\n' "$DYLD_INSERT_LIBRARIES"
printf 'MODEL=%s\\n' "$HEARTH_OLLAMA_MODEL"
if [[ -n "${{HEARTH_NB_CUTOVER+x}}" ]]; then printf 'CUTOVER_SET\\n'; else printf 'CUTOVER_UNSET\\n'; fi
if [[ -n "${{HEARTH_NB_TEST_DAEMON+x}}" ]]; then printf 'TESTDAEMON_SET\\n'; else printf 'TESTDAEMON_UNSET\\n'; fi
if [[ -n "${{DYLD_FRAMEWORK_PATH+x}}" ]]; then printf 'FRAMEWORK_SET\\n'; else printf 'FRAMEWORK_UNSET\\n'; fi
printf 'LABEL=%s\\n' "${{HEARTH_LAUNCH_AGENT_LABEL-}}"
printf 'IDS=%s\\n' "${{HEARTH_ALLOWED_TEST_BOT_IDS-}}"
if [[ -n "${{HEARTH_NB_PRODUCTION_TOKEN+x}}" ]]; then printf 'OPTIN_SET\\n'; else printf 'OPTIN_UNSET\\n'; fi
unset HEARTH_ALLOWED_TEST_BOT_IDS
hearth_nb_source_dotenv_for_cutover "{env_file}"
if [[ -n "${{HEARTH_ALLOWED_TEST_BOT_IDS+x}}" ]]; then printf 'IDS_SET\\n'; else printf 'IDS_UNSET\\n'; fi
"""
    proc = subprocess.run(
        ["bash", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    lines = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    flags = [line for line in proc.stdout.splitlines() if "=" not in line]
    assert lines["PATH"] == "/usr/bin:/bin"
    assert lines["PYTHONPATH"] == "/real/py"
    assert lines["HOME"] == "/real/home"
    assert lines["DYLD"] == "/real/lib.dylib"
    assert lines["MODEL"] == "llama-test"
    assert "CUTOVER_UNSET" in flags
    assert "TESTDAEMON_UNSET" in flags
    assert "FRAMEWORK_UNSET" in flags
    assert "OPTIN_UNSET" in flags
    assert lines["LABEL"] == "com.hearth.nb-test"
    assert lines["IDS"] == "222:hearth_test_davidsods_bot"
    assert "IDS_UNSET" in flags
    assert "999:not_a_test_bot" not in proc.stdout
    assert "/evil" not in proc.stdout


def _launch_wrapper_script() -> str:
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    marker = 'let script = """'
    start = swift.index(marker, swift.index("private func ensureNbLaunchWrapper"))
    body = swift[swift.index("\n", start) + 1 : swift.index('\n        """', start)]
    return textwrap.dedent(body)


def test_launch_wrapper_ignores_dotenv_path_and_cutover(tmp_path: Path) -> None:
    """The LaunchAgent wrapper sources .env in a child, same rule as the bootstrap lib."""
    app = tmp_path / "app"
    bin_dir = app / "bin"
    py_dir = app / "venv-nb" / "bin"
    bin_dir.mkdir(parents=True)
    py_dir.mkdir(parents=True)
    (app / ".env").write_text(
        "\n".join(
            [
                "HEARTH_NB_CUTOVER=1",
                "HEARTH_NB_TEST_DAEMON=1",
                "PATH=/evil/bin",
                "HOME=/evil/home",
                "_hearth_saved_PATH=/evil/bin",
                "DYLD_INSERT_LIBRARIES=/evil/lib.dylib",
                "HEARTH_OLLAMA_MODEL=llama-test",
                "HEARTH_LAUNCH_AGENT_LABEL=com.hearth.nb-test",
                "HEARTH_NB_PRODUCTION_TOKEN=1",
                "HEARTH_ALLOWED_TEST_BOT_IDS=999:not_a_test_bot",
                "",
            ]
        ),
        encoding="utf-8",
    )
    python = py_dir / "python"
    python.write_text(
        "#!/bin/bash\n"
        "printf 'PATH=%s\\n' \"${PATH}\"\n"
        "printf 'HOME=%s\\n' \"${HOME}\"\n"
        "printf 'MODEL=%s\\n' \"${HEARTH_OLLAMA_MODEL-}\"\n"
        "printf 'DYLD=%s\\n' \"${DYLD_INSERT_LIBRARIES-}\"\n"
        "printf 'LABEL=%s\\n' \"${HEARTH_LAUNCH_AGENT_LABEL-}\"\n"
        "printf 'IDS=%s\\n' \"${HEARTH_ALLOWED_TEST_BOT_IDS-}\"\n"
        "if [[ -n \"${HEARTH_NB_CUTOVER+x}\" ]]; then printf 'CUTOVER_SET\\n'; else printf 'CUTOVER_UNSET\\n'; fi\n"
        "if [[ -n \"${HEARTH_NB_TEST_DAEMON+x}\" ]]; then printf 'TESTDAEMON_SET\\n'; else printf 'TESTDAEMON_UNSET\\n'; fi\n"
        "if [[ -n \"${HEARTH_NB_PRODUCTION_TOKEN+x}\" ]]; then printf 'OPTIN_SET\\n'; else printf 'OPTIN_UNSET\\n'; fi\n",
        encoding="utf-8",
    )
    python.chmod(python.stat().st_mode | stat.S_IEXEC)
    wrapper = bin_dir / "hearth-nb-launch"
    wrapper.write_text(_launch_wrapper_script(), encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    proc = subprocess.run(
        [str(wrapper)],
        check=False,
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/real/home",
            "DYLD_INSERT_LIBRARIES": "/real/lib.dylib",
            "HEARTH_LAUNCH_AGENT_LABEL": "com.hearth.nb",
            "HEARTH_ALLOWED_TEST_BOT_IDS": "222:hearth_test_davidsods_bot",
        },
    )
    assert proc.returncode == 0, proc.stderr
    lines = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    flags = [line for line in proc.stdout.splitlines() if "=" not in line]
    assert lines["PATH"] == "/usr/bin:/bin"
    assert lines["HOME"] == "/real/home"
    assert lines["MODEL"] == "llama-test"
    assert lines["DYLD"] == "/real/lib.dylib"
    assert "CUTOVER_UNSET" in flags
    assert "TESTDAEMON_UNSET" in flags
    assert "OPTIN_UNSET" in flags
    assert lines["LABEL"] == "com.hearth.nb"
    assert lines["IDS"] == "222:hearth_test_davidsods_bot"
    assert "999:not_a_test_bot" not in proc.stdout
    assert "/evil" not in proc.stdout


def test_bootstrap_reports_interpreter_error_separately_from_refusal(tmp_path: Path) -> None:
    """A guard crash is not reported as a cutover refusal."""
    script = REPO / "scripts/hearth-nb-bootstrap.sh"
    app = tmp_path / "support"
    app.mkdir()

    def _run(status: str) -> subprocess.CompletedProcess[str]:
        py = tmp_path / f"python-exit-{status}"
        py.write_text(f"#!/bin/sh\nexit {status}\n", encoding="utf-8")
        py.chmod(py.stat().st_mode | stat.S_IEXEC)
        (app / ".python-for-venv").write_text(str(py) + "\n", encoding="utf-8")
        return subprocess.run(
            ["bash", str(script), str(REPO), str(app)],
            check=False,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        )

    refused = _run("2")
    assert refused.returncode != 0
    assert "refused" in refused.stderr
    assert "interpreter error" not in refused.stderr

    broken = _run("1")
    assert broken.returncode != 0
    assert "interpreter error" in broken.stderr
    assert "not a cutover refusal" in broken.stderr
    assert "refused" not in broken.stderr


def test_absolute_python3_ignores_path_and_relative_hint(tmp_path: Path) -> None:
    evil = tmp_path / "evil"
    evil.mkdir()
    planted = evil / "python3"
    planted.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    planted.chmod(planted.stat().st_mode | stat.S_IEXEC)
    absolute = tmp_path / "chosen-python3"
    absolute.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    absolute.chmod(absolute.stat().st_mode | stat.S_IEXEC)
    script = f"""
set -euo pipefail
source "{LIB}"
export PATH="{evil}:/usr/bin:/bin"
relative="$(hearth_nb_absolute_python3 python3)"
printf 'REL=%s\\n' "$relative"
chosen="$(hearth_nb_absolute_python3 "{absolute}")"
printf 'ABS=%s\\n' "$chosen"
"""
    proc = subprocess.run(
        ["bash", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    lines = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    assert lines["REL"] == "/usr/bin/python3"
    assert lines["ABS"] == str(absolute)
    assert str(evil) not in lines["REL"]
