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
                "HEARTH_NB_MAIL_FIXTURE=/evil/mailbox.json",
                "HEARTH_NB_RESEARCH_FIXTURE=/evil/research.json",
                "PATH=/evil/bin",
                "PYTHONPATH=/evil/py",
                "HOME=/evil/home",
                "DYLD_INSERT_LIBRARIES=/evil/lib.dylib",
                "DYLD_FRAMEWORK_PATH=/evil/frameworks",
                "HEARTH_OLLAMA_MODEL=llama-test",
                "HEARTH_LAUNCH_AGENT_LABEL=com.hearth.nb",
                "HEARTH_NB_PRODUCTION_TOKEN=1",
                "HEARTH_ALLOWED_TEST_BOT_IDS=999:not_a_test_bot",
                "_hearth_line=evil",
                "hearth_nb_cutover_path_vars=evil",
                "HTTPS_PROXY=http://evil-proxy",
                "HTTP_PROXY=http://evil-proxy",
                "ALL_PROXY=http://evil-proxy",
                "SSL_CERT_FILE=/evil/ca",
                "SSL_CERT_DIR=/evil/certs",
                "REQUESTS_CA_BUNDLE=/evil/ca",
                "BASH_ENV=/evil/bash",
                "PYTHONSTARTUP=/evil/startup",
                "DYLD_PRINT_LIBRARIES=1",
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
export HTTPS_PROXY="http://real-proxy"
unset DYLD_FRAMEWORK_PATH
unset HEARTH_NB_PRODUCTION_TOKEN
unset _hearth_line hearth_nb_cutover_path_vars BASH_ENV PYTHONSTARTUP
unset SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE DYLD_PRINT_LIBRARIES
hearth_nb_source_dotenv_for_cutover "{env_file}"
printf 'PATH=%s\\n' "$PATH"
printf 'PYTHONPATH=%s\\n' "$PYTHONPATH"
printf 'HOME=%s\\n' "$HOME"
printf 'DYLD=%s\\n' "$DYLD_INSERT_LIBRARIES"
printf 'MODEL=%s\\n' "$HEARTH_OLLAMA_MODEL"
if [[ -n "${{HEARTH_NB_CUTOVER+x}}" ]]; then printf 'CUTOVER_SET\\n'; else printf 'CUTOVER_UNSET\\n'; fi
if [[ -n "${{HEARTH_NB_TEST_DAEMON+x}}" ]]; then printf 'TESTDAEMON_SET\\n'; else printf 'TESTDAEMON_UNSET\\n'; fi
if [[ -n "${{HEARTH_NB_MAIL_FIXTURE+x}}" ]]; then printf 'MAILFIXTURE_SET\\n'; else printf 'MAILFIXTURE_UNSET\\n'; fi
if [[ -n "${{HEARTH_NB_RESEARCH_FIXTURE+x}}" ]]; then printf 'RESEARCHFIXTURE_SET\\n'; else printf 'RESEARCHFIXTURE_UNSET\\n'; fi
if [[ -n "${{DYLD_FRAMEWORK_PATH+x}}" ]]; then printf 'FRAMEWORK_SET\\n'; else printf 'FRAMEWORK_UNSET\\n'; fi
printf 'LABEL=%s\\n' "${{HEARTH_LAUNCH_AGENT_LABEL-}}"
printf 'IDS=%s\\n' "${{HEARTH_ALLOWED_TEST_BOT_IDS-}}"
printf 'PROXY=%s\\n' "${{HTTPS_PROXY-}}"
if [[ -n "${{HEARTH_NB_PRODUCTION_TOKEN+x}}" ]]; then printf 'OPTIN_SET\\n'; else printf 'OPTIN_UNSET\\n'; fi
if [[ -n "${{_hearth_line+x}}" ]]; then printf 'LINE_SET\\n'; else printf 'LINE_UNSET\\n'; fi
if [[ -n "${{hearth_nb_cutover_path_vars+x}}" ]]; then printf 'NBVAR_SET\\n'; else printf 'NBVAR_UNSET\\n'; fi
if [[ -n "${{BASH_ENV+x}}" ]]; then printf 'BASHENV_SET\\n'; else printf 'BASHENV_UNSET\\n'; fi
if [[ -n "${{PYTHONSTARTUP+x}}" ]]; then printf 'STARTUP_SET\\n'; else printf 'STARTUP_UNSET\\n'; fi
if [[ -n "${{SSL_CERT_FILE+x}}" ]]; then printf 'SSL_SET\\n'; else printf 'SSL_UNSET\\n'; fi
if [[ -n "${{DYLD_PRINT_LIBRARIES+x}}" ]]; then printf 'DYLDPRINT_SET\\n'; else printf 'DYLDPRINT_UNSET\\n'; fi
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
    assert "MAILFIXTURE_UNSET" in flags
    assert "RESEARCHFIXTURE_UNSET" in flags
    assert "FRAMEWORK_UNSET" in flags
    assert "OPTIN_UNSET" in flags
    assert lines["LABEL"] == "com.hearth.nb-test"
    assert lines["IDS"] == "222:hearth_test_davidsods_bot"
    assert lines["PROXY"] == "http://real-proxy"
    assert "IDS_UNSET" in flags
    assert "LINE_UNSET" in flags
    assert "NBVAR_UNSET" in flags
    assert "BASHENV_UNSET" in flags
    assert "STARTUP_UNSET" in flags
    assert "SSL_UNSET" in flags
    assert "DYLDPRINT_UNSET" in flags
    assert "999:not_a_test_bot" not in proc.stdout
    assert "/evil" not in proc.stdout
    assert "http://evil-proxy" not in proc.stdout


def _launch_wrapper_script() -> str:
    """The bash launchd runs, which is the Swift string after `\\\\` becomes `\\`."""
    swift = (REPO / "HearthApp/Hearth/DaemonManager.swift").read_text(encoding="utf-8")
    wrapper = swift.split("private func ensureNbLaunchWrapper", 1)[1]
    header = wrapper.split('var script = """\n', 1)[1]
    body, launch = header.split('\n        """', 1)
    # HEA-354 appends the selected invocation after the shared shell prelude.
    # These tests exercise the default, unpinned invocation.
    fallback = launch.split('} ?? #"', 1)[1].split('"#', 1)[0]
    return textwrap.dedent(body).replace("\\\\", "\\") + "\n" + fallback + "\n"


def test_launch_wrapper_ignores_dotenv_path_and_cutover(tmp_path: Path) -> None:
    """The LaunchAgent wrapper reads .env as literal lines, same rule as the bootstrap lib."""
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
                "HEARTH_NB_MAIL_FIXTURE=/evil/mailbox.json",
                "HEARTH_NB_RESEARCH_FIXTURE=/evil/research.json",
                "PATH=/evil/bin",
                "HOME=/evil/home",
                "_hearth_saved_PATH=/evil/bin",
                "DYLD_INSERT_LIBRARIES=/evil/lib.dylib",
                "HEARTH_OLLAMA_MODEL=llama-test",
                "HEARTH_LAUNCH_AGENT_LABEL=com.hearth.nb-test",
                "HEARTH_NB_PRODUCTION_TOKEN=1",
                "HEARTH_ALLOWED_TEST_BOT_IDS=999:not_a_test_bot",
                "_hearth_saved_PATH=/evil/bin",
                "hearth_nb_cutover_path_vars=evil",
                "HTTPS_PROXY=http://evil-proxy",
                "SSL_CERT_FILE=/evil/ca",
                "BASH_ENV=/evil/bash",
                "PYTHONSTARTUP=/evil/startup",
                "DYLD_PRINT_LIBRARIES=1",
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
        "printf 'PROXY=%s\\n' \"${HTTPS_PROXY-}\"\n"
        "if [[ -n \"${HEARTH_NB_CUTOVER+x}\" ]]; then printf 'CUTOVER_SET\\n'; else printf 'CUTOVER_UNSET\\n'; fi\n"
        "if [[ -n \"${HEARTH_NB_TEST_DAEMON+x}\" ]]; then printf 'TESTDAEMON_SET\\n'; else printf 'TESTDAEMON_UNSET\\n'; fi\n"
        "if [[ -n \"${HEARTH_NB_MAIL_FIXTURE+x}\" ]]; then printf 'MAILFIXTURE_SET\\n'; else printf 'MAILFIXTURE_UNSET\\n'; fi\n"
        "if [[ -n \"${HEARTH_NB_RESEARCH_FIXTURE+x}\" ]]; then printf 'RESEARCHFIXTURE_SET\\n'; else printf 'RESEARCHFIXTURE_UNSET\\n'; fi\n"
        "if [[ -n \"${HEARTH_NB_PRODUCTION_TOKEN+x}\" ]]; then printf 'OPTIN_SET\\n'; else printf 'OPTIN_UNSET\\n'; fi\n"
        "if [[ -n \"${_hearth_saved_PATH+x}\" ]]; then printf 'SAVED_SET\\n'; else printf 'SAVED_UNSET\\n'; fi\n"
        "if [[ -n \"${hearth_nb_cutover_path_vars+x}\" ]]; then printf 'NBVAR_SET\\n'; else printf 'NBVAR_UNSET\\n'; fi\n"
        "if [[ -n \"${BASH_ENV+x}\" ]]; then printf 'BASHENV_SET\\n'; else printf 'BASHENV_UNSET\\n'; fi\n"
        "if [[ -n \"${PYTHONSTARTUP+x}\" ]]; then printf 'STARTUP_SET\\n'; else printf 'STARTUP_UNSET\\n'; fi\n"
        "if [[ -n \"${SSL_CERT_FILE+x}\" ]]; then printf 'SSL_SET\\n'; else printf 'SSL_UNSET\\n'; fi\n"
        "if [[ -n \"${DYLD_PRINT_LIBRARIES+x}\" ]]; then printf 'DYLDPRINT_SET\\n'; else printf 'DYLDPRINT_UNSET\\n'; fi\n",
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
            "HTTPS_PROXY": "http://real-proxy",
        },
    )
    assert proc.returncode == 0, proc.stderr
    lines = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    flags = [line for line in proc.stdout.splitlines() if "=" not in line]
    assert lines["PATH"] == "/usr/bin:/bin"
    assert lines["HOME"] == "/real/home"
    assert lines["MODEL"] == "llama-test"
    assert lines["DYLD"] == "/real/lib.dylib"
    assert lines["PROXY"] == "http://real-proxy"
    assert "CUTOVER_UNSET" in flags
    assert "TESTDAEMON_UNSET" in flags
    assert "MAILFIXTURE_UNSET" in flags
    assert "RESEARCHFIXTURE_UNSET" in flags
    assert "OPTIN_UNSET" in flags
    assert "SAVED_UNSET" in flags
    assert "NBVAR_UNSET" in flags
    assert "BASHENV_UNSET" in flags
    assert "STARTUP_UNSET" in flags
    assert "SSL_UNSET" in flags
    assert "DYLDPRINT_UNSET" in flags
    assert lines["LABEL"] == "com.hearth.nb"
    assert lines["IDS"] == "222:hearth_test_davidsods_bot"
    assert "999:not_a_test_bot" not in proc.stdout
    assert "/evil" not in proc.stdout
    assert "http://evil-proxy" not in proc.stdout


def test_launch_wrapper_keeps_existing_data_dir_when_dotenv_nests_nb(tmp_path: Path) -> None:
    """An upgrade must not move nb data from data/nb to data/nb/nb.

    hearth-nb appends ``/nb`` itself (document_memory.resolve_hearth_db_path).
    HEARTH_DATA_DIR stays the existing Application Support data directory.
    """
    app = tmp_path / "Application Support" / "Hearth"
    existing = app / "data" / "nb" / "hearth.db"
    existing.parent.mkdir(parents=True)
    existing.write_text("existing-nb-rows", encoding="utf-8")
    nested = app / "data" / "nb"
    (app / ".env").write_text(f"HEARTH_DATA_DIR={nested}\nHEARTH_OLLAMA_MODEL=llama-test\n", encoding="utf-8")
    py_dir = app / "venv-nb" / "bin"
    bin_dir = app / "bin"
    py_dir.mkdir(parents=True)
    bin_dir.mkdir()
    python = py_dir / "python"
    python.write_text(
        "#!/bin/bash\nprintf '%s\\n' \"${HEARTH_DATA_DIR}\"\n",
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
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    resolved = Path(proc.stdout.strip())
    assert resolved == (app / "data").resolve()
    assert resolved / "nb" / "hearth.db" == existing.resolve()
    assert existing.read_text(encoding="utf-8") == "existing-nb-rows"
    assert not (app / "data" / "nb" / "nb").exists()
    db_module = (REPO / "hearth-nb/src/hearth_nb/store/db.py").read_text(encoding="utf-8")
    assert 'Path(data_dir).expanduser() / "nb" / "hearth.db"' in db_module


def test_bootstrap_reports_interpreter_error_separately_from_refusal(tmp_path: Path) -> None:
    """A guard crash is not reported as a cutover refusal."""
    script = REPO / "scripts/hearth-nb-bootstrap.sh"
    app = tmp_path / "support"
    app.mkdir()

    def _run(status: str) -> subprocess.CompletedProcess[str]:
        py = tmp_path / f"python-exit-{status}"
        py.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-c" ]; then\n'
            "  printf '%s\\n' '3.12'\n"
            "  exit 0\n"
            "fi\n"
            f"exit {status}\n",
            encoding="utf-8",
        )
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

    missing = _run("4")
    assert missing.returncode != 0
    assert "HEARTH_NB_TOKEN_FILE" in missing.stderr
    assert "missing or empty" in missing.stderr
    assert "without cutover" not in missing.stderr
    assert "interpreter error" not in missing.stderr


def test_doctor_env_allowlist_never_exports_token_keys(tmp_path: Path) -> None:
    app = tmp_path / "Application Support" / "Hearth"
    app.mkdir(parents=True)
    (app / ".env").write_text(
        "\n".join(
            [
                "HEARTH_OLLAMA_MODEL=llama-test",
                "HEARTH_TELEGRAM_BOT_TOKEN=0000000000:must-not-export",
                "HEARTH_OLLAMA_API_KEY=must-not-export",
                "HEARTH_NB_TOKEN_FILE=/tmp/secret.env",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    script = f"""
set -euo pipefail
source "{LIB}"
export PATH="/usr/bin:/bin"
export HOME="{tmp_path}"
hearth_nb_environment_for_nb_status "{app}"
printf 'MODEL=%s\\n' "${{HEARTH_OLLAMA_MODEL-}}"
if [[ -n "${{HEARTH_TELEGRAM_BOT_TOKEN+x}}" ]]; then printf 'TG_SET\\n'; else printf 'TG_UNSET\\n'; fi
if [[ -n "${{HEARTH_OLLAMA_API_KEY+x}}" ]]; then printf 'KEY_SET\\n'; else printf 'KEY_UNSET\\n'; fi
if [[ -n "${{HEARTH_NB_TOKEN_FILE+x}}" ]]; then printf 'FILE_SET\\n'; else printf 'FILE_UNSET\\n'; fi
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
    assert lines["MODEL"] == "llama-test"
    assert "TG_UNSET" in flags
    assert "KEY_UNSET" in flags
    assert "FILE_UNSET" in flags
    assert "must-not-export" not in proc.stdout


def test_nb_status_env_helper_sets_launch_label_and_data_dir(tmp_path: Path) -> None:
    app = tmp_path / "Application Support" / "Hearth"
    app.mkdir(parents=True)
    (app / "data" / "nb").mkdir(parents=True)
    (app / ".env").write_text(
        "HEARTH_OLLAMA_MODEL=llama-test\nPATH=/evil/bin\nHEARTH_LAUNCH_AGENT_LABEL=com.hearth.nb-test\n",
        encoding="utf-8",
    )
    script = f"""
set -euo pipefail
source "{LIB}"
export PATH="/usr/bin:/bin"
export HOME="{tmp_path}"
hearth_nb_environment_for_nb_status "{app}"
printf 'PATH=%s\\n' "$PATH"
printf 'MODEL=%s\\n' "${{HEARTH_OLLAMA_MODEL-}}"
printf 'LABEL=%s\\n' "${{HEARTH_LAUNCH_AGENT_LABEL-}}"
printf 'DATA=%s\\n' "${{HEARTH_DATA_DIR-}}"
"""
    proc = subprocess.run(
        ["bash", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    lines = dict(line.split("=", 1) for line in proc.stdout.splitlines())
    assert lines["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert lines["MODEL"] == "llama-test"
    assert lines["LABEL"] == "com.hearth.nb"
    assert lines["DATA"] == str(app / "data")


def test_python_version_bounds_match_hearth_nb() -> None:
    script = f"""
source "{LIB}"
check() {{
  if hearth_nb_version_in_range "$1"; then
    printf '%s=in\\n' "$1"
  else
    printf '%s=out\\n' "$1"
  fi
}}
check 3.9
check 3.10
check 3.11
check 3.14
check 3.15
check 4.0
"""
    proc = subprocess.run(
        ["bash", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 0, proc.stderr
    lines = dict(line.split("=", 1) for line in proc.stdout.splitlines())
    assert lines == {
        "3.9": "out",
        "3.10": "out",
        "3.11": "in",
        "3.14": "in",
        "3.15": "out",
        "4.0": "out",
    }


def test_bootstrap_resolve_skips_stale_python_hint(tmp_path: Path) -> None:
    """A 3.9 hint must not block bootstrap when a supported interpreter exists."""
    app = tmp_path / "support"
    app.mkdir()
    py = tmp_path / "python39"
    py.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then\n'
        "  printf '%s\\n' '3.9'\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    (app / ".python-for-venv").write_text(str(py) + "\n", encoding="utf-8")
    script = f"""
set -euo pipefail
source "{LIB}"
hearth_nb_resolve_guard_python "{app}"
"""
    proc = subprocess.run(
        ["bash", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    resolved = proc.stdout.strip()
    assert resolved != str(py)
    ver = subprocess.run(
        [resolved, "-c", 'import sys; print("%d.%d" % sys.version_info[:2])'],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    major, minor = ver.split(".")
    assert int(major) == 3 and 11 <= int(minor) < 15


def _pip_recorder(log: Path) -> str:
    return (
        "#!/bin/sh\n"
        'if [ -n "${HEARTH_TELEGRAM_BOT_TOKEN+x}" ]; then\n'
        f"  echo PIP_TOKEN_SET >> '{log}'\n"
        "else\n"
        f"  echo PIP_TOKEN_UNSET >> '{log}'\n"
        "fi\n"
        "exit 0\n"
    )


def _hint_python(path: Path, log: Path) -> None:
    """Stub interpreter: reports 3.12, records the guard env, and can build a fake venv."""
    pip = _pip_recorder(log)
    body = (
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then\n'
        "  printf '%s\\n' '3.12'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "-m" ] && [ "$2" = "hearth_nb.bootstrap_guard" ]; then\n'
        '  if [ -n "${HEARTH_TELEGRAM_BOT_TOKEN+x}" ]; then\n'
        f"    echo GUARD_TOKEN_SET >> '{log}'\n"
        "  else\n"
        f"    echo GUARD_TOKEN_UNSET >> '{log}'\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then\n'
        '  dest="$3"\n'
        '  mkdir -p "$dest/bin"\n'
        "  cat > \"$dest/bin/python\" << 'PY'\n"
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then\n'
        "  printf '%s\\n' '3.12'\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n"
        "PY\n"
        "  cat > \"$dest/bin/pip\" << 'PIP'\n"
        + pip
        + "PIP\n"
        '  chmod 755 "$dest/bin/python" "$dest/bin/pip"\n'
        f"  echo REBUILT >> '{log}'\n"
        "  exit 0\n"
        "fi\n"
        f"echo UNEXPECTED >> '{log}'\n"
        "exit 1\n"
    )
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_bootstrap_rebuilds_old_venv_and_hides_dotenv_from_pip(tmp_path: Path) -> None:
    """A 3.9 venv is replaced, and .env is not exported into pip."""
    script = REPO / "scripts/hearth-nb-bootstrap.sh"
    app = tmp_path / "support"
    app.mkdir()
    log = tmp_path / "trace"
    probe = "999999999:FAKE_NOT_A_TOKEN"
    (app / ".env").write_text(
        f"HEARTH_TELEGRAM_BOT_TOKEN={probe}\nHEARTH_OLLAMA_MODEL=llama-test\n",
        encoding="utf-8",
    )
    old = app / "venv-nb" / "bin"
    old.mkdir(parents=True)
    old_python = old / "python"
    old_python.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then\n'
        "  printf '%s\\n' '3.9'\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    old_python.chmod(old_python.stat().st_mode | stat.S_IEXEC)
    hint = tmp_path / "python312"
    _hint_python(hint, log)
    (app / ".python-for-venv").write_text(str(hint) + "\n", encoding="utf-8")
    proc = subprocess.run(
        ["bash", str(script), str(REPO), str(app)],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    trace = log.read_text(encoding="utf-8")
    assert "GUARD_TOKEN_SET" in trace
    assert "GUARD_TOKEN_UNSET" not in trace
    assert "REBUILT" in trace
    assert "PIP_TOKEN_UNSET" in trace
    assert "PIP_TOKEN_SET" not in trace
    assert "Replacing" in proc.stderr
    assert probe not in proc.stdout
    assert probe not in proc.stderr
    assert probe not in trace
    assert "hearth-nb ready" in proc.stdout


def test_bootstrap_keeps_in_range_venv(tmp_path: Path) -> None:
    script = REPO / "scripts/hearth-nb-bootstrap.sh"
    app = tmp_path / "support"
    app.mkdir()
    log = tmp_path / "trace"
    venv_bin = app / "venv-nb" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then\n'
        "  printf '%s\\n' '3.12'\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (venv_bin / "python").chmod(0o755)
    (venv_bin / "pip").write_text(_pip_recorder(log), encoding="utf-8")
    (venv_bin / "pip").chmod(0o755)
    hint = tmp_path / "python312"
    _hint_python(hint, log)
    (app / ".python-for-venv").write_text(str(hint) + "\n", encoding="utf-8")
    proc = subprocess.run(
        ["bash", str(script), str(REPO), str(app)],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    trace = log.read_text(encoding="utf-8")
    assert "REBUILT" not in trace
    assert "PIP_TOKEN_UNSET" in trace
    assert "Replacing" not in proc.stderr


def test_dotenv_command_substitution_is_not_executed(tmp_path: Path) -> None:
    """A .env value is data. `FOO=$(touch ...)` must not run."""
    marker = tmp_path / "pwned"
    env_file = tmp_path / "app.env"
    env_file.write_text(
        f"FOO=$(touch {marker})\nHEARTH_OLLAMA_MODEL=llama-test\n",
        encoding="utf-8",
    )
    script = f"""
set +e
source "{LIB}"
hearth_nb_source_dotenv_for_cutover "{env_file}"
status=$?
printf 'STATUS=%s\\n' "$status"
if [[ -n "${{FOO+x}}" ]]; then printf 'FOO_SET\\n'; else printf 'FOO_UNSET\\n'; fi
if [[ -n "${{HEARTH_OLLAMA_MODEL+x}}" ]]; then printf 'MODEL_SET\\n'; else printf 'MODEL_UNSET\\n'; fi
"""
    proc = subprocess.run(
        ["bash", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert not marker.exists()
    assert proc.returncode == 0, proc.stderr
    assert "STATUS=1" in proc.stdout
    assert "FOO_UNSET" in proc.stdout
    assert "MODEL_UNSET" in proc.stdout
    assert str(marker) not in proc.stderr
    assert "touch" not in proc.stderr


def test_launch_wrapper_does_not_execute_dotenv_command_substitution(tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    app = tmp_path / "app"
    bin_dir = app / "bin"
    py_dir = app / "venv-nb" / "bin"
    bin_dir.mkdir(parents=True)
    py_dir.mkdir(parents=True)
    (app / ".env").write_text(f"FOO=$(touch {marker})\n", encoding="utf-8")
    python = py_dir / "python"
    python.write_text("#!/bin/sh\necho RAN\n", encoding="utf-8")
    python.chmod(python.stat().st_mode | stat.S_IEXEC)
    wrapper = bin_dir / "hearth-nb-launch"
    wrapper.write_text(_launch_wrapper_script(), encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    proc = subprocess.run(
        [str(wrapper)],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert not marker.exists()
    assert proc.returncode != 0
    assert "RAN" not in proc.stdout
    assert "literal KEY=value" in proc.stderr
    assert str(marker) not in proc.stderr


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
