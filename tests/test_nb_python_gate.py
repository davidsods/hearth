"""Repo bootstrap refuses a venv-nb Python outside >=3.11,<3.15."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _write_fake_python(directory: Path, version: str, *, probe_exit: int = 0) -> Path:
    parts = tuple(int(piece) for piece in version.split("."))
    gate_exit = 0 if (3, 11) <= parts[:2] < (3, 15) else 1
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "python3.13"
    path.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            if [ "$1" = "-c" ]; then
              case "$2" in
                *print*)
                  printf '%s\\n' '{version}'
                  exit {probe_exit}
                  ;;
              esac
              exit {gate_exit}
            fi
            exit 1
            """
        ),
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_shell_gate_rejects_python_315_even_when_the_probe_exits_nonzero(tmp_path: Path) -> None:
    fake = _write_fake_python(tmp_path, "3.15.0", probe_exit=1)
    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        # shellcheck source=lib/hearth-nb-python.sh
        source "{REPO / "scripts/lib/hearth-nb-python.sh"}"
        hearth_nb_require_python "{fake}"
        """
    )
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "3.15.0" in proc.stderr
    assert ">=3.11,<3.15" in proc.stderr


def test_shell_gate_accepts_the_running_interpreter() -> None:
    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        # shellcheck source=lib/hearth-nb-python.sh
        source "{REPO / "scripts/lib/hearth-nb-python.sh"}"
        hearth_nb_require_python "{sys.executable}"
        """
    )
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_repo_python_hint_is_used_and_out_of_range_fails(tmp_path: Path) -> None:
    app = tmp_path / "Application Support" / "Hearth"
    app.mkdir(parents=True)
    fake = _write_fake_python(tmp_path / "bin", "3.15.0")
    (app / ".python-for-venv").write_text(str(fake) + "\n", encoding="utf-8")
    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        # shellcheck source=lib/hearth-nb-python.sh
        source "{REPO / "scripts/lib/hearth-nb-python.sh"}"
        hearth_nb_resolve_repo_python "{app}"
        """
    )
    env = os.environ.copy()
    env["PATH"] = "/usr/bin:/bin"
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 1
    assert "3.15.0" in proc.stderr


def test_bootstrap_guard_python_falls_back_when_hint_is_315(tmp_path: Path) -> None:
    app = tmp_path / "Application Support" / "Hearth"
    app.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bad = _write_fake_python(bin_dir, "3.15.0")
    good = _write_fake_python(bin_dir, "3.14.0")
    good.unlink()
    good = bin_dir / "python3.14"
    good.write_text(
        textwrap.dedent(
            """\
            #!/bin/sh
            if [ "$1" = "-c" ]; then
              printf '%s\\n' '3.14'
              exit 0
            fi
            exit 0
            """
        ),
        encoding="utf-8",
    )
    good.chmod(good.stat().st_mode | stat.S_IXUSR)
    (app / ".python-for-venv").write_text(str(bad) + "\n", encoding="utf-8")
    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        # shellcheck source=lib/hearth-nb-cutover-env.sh
        source "{REPO / "scripts/lib/hearth-nb-cutover-env.sh"}"
        hearth_nb_resolve_guard_python "{app}"
        """
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == str(good)


def test_missing_hint_discovers_python313_and_writes_it(tmp_path: Path) -> None:
    app = tmp_path / "Hearth"
    app.mkdir()
    fake = _write_fake_python(tmp_path / "bin", "3.13.1")
    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        # shellcheck source=lib/hearth-nb-python.sh
        source "{REPO / "scripts/lib/hearth-nb-python.sh"}"
        hearth_nb_resolve_repo_python "{app}"
        """
    )
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path / 'bin'}:/usr/bin:/bin"
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == str(fake)
    assert (app / ".python-for-venv").read_text(encoding="utf-8").strip() == str(fake)


def test_install_dev_pins_python_for_venv_to_313() -> None:
    text = (REPO / "scripts/install-dev.sh").read_text(encoding="utf-8")
    nb_start = text.index("select_python_for_nb_venv()")
    nb_body = text[nb_start : text.index("\npython_triple_supported_for_legacy()", nb_start)]
    assert "python3.13" in nb_body
    assert "python@3.13" in nb_body
    legacy_start = text.index("select_python_for_legacy_venv()")
    legacy_body = text[legacy_start : text.index("\nbootstrap_nb_venv_if_selected()", legacy_start)]
    assert "for minor in 12" in legacy_body
    assert "nb_engine_explicitly_selected" in text
