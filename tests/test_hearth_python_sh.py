"""hearth-python.sh venv resolution (Ubuntu CI, fake venv path)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "scripts" / "lib" / "hearth-python.sh"


def _bash_snippet(extra_env: dict[str, str], body: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **extra_env}
    script = f'# shellcheck source=lib/hearth-python.sh\nsource "{LIB}"\n{body}\n'
    return subprocess.run(
        ["bash", "-c", script],
        text=True,
        cwd=REPO / "scripts",
        env=env,
        capture_output=True,
        timeout=30,
        check=False,
    )


def test_hearth_resolve_python_uses_venv(tmp_path: Path) -> None:
    sup = tmp_path / "Application Support" / "Hearth"
    py = sup / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/usr/bin/env true\n", encoding="utf-8")
    py.chmod(0o755)
    proc = _bash_snippet(
        {"HEARTH_APP_SUPPORT": str(sup)},
        'hearth_resolve_python && printf "%s" "$HEARTH_PYTHON"',
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == str(py)


def test_hearth_resolve_python_honors_existing_env(tmp_path: Path) -> None:
    custom = tmp_path / "custom-python"
    custom.write_text("#!/usr/bin/env true\n", encoding="utf-8")
    custom.chmod(0o755)
    proc = _bash_snippet(
        {"HEARTH_PYTHON": str(custom)},
        'hearth_resolve_python && printf "%s" "$HEARTH_PYTHON"',
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == str(custom)


def test_hearth_resolve_python_missing_fails(tmp_path: Path) -> None:
    sup = tmp_path / "empty-support"
    sup.mkdir()
    proc = _bash_snippet(
        {"HEARTH_APP_SUPPORT": str(sup)},
        "if hearth_resolve_python; then exit 9; fi; hearth_python_missing_message",
    )
    assert proc.returncode == 0, proc.stderr
    assert "Install & start" in proc.stdout