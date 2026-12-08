"""venv-nb Python must be >=3.11 and <3.15."""

from __future__ import annotations

import sys

import pytest

from hearth_nb.doctor import _check_python, run_doctor
from hearth_nb.python_runtime import (
    interpreter_supported,
    require_supported_python,
    unsupported_python_message,
)


@pytest.mark.parametrize(
    "version",
    [(3, 11, 0), (3, 12, 9), (3, 13, 1), (3, 14, 2)],
)
def test_supported_python_versions(version: tuple[int, int, int]) -> None:
    assert interpreter_supported(version)
    require_supported_python(version)


@pytest.mark.parametrize("version", [(3, 10, 12), (3, 15, 0), (3, 15, 1), (4, 0, 0)])
def test_unsupported_python_versions_fail_loudly(
    version: tuple[int, int, int], capsys: pytest.CaptureFixture[str]
) -> None:
    assert not interpreter_supported(version)
    with pytest.raises(SystemExit) as raised:
        require_supported_python(version)
    assert raised.value.code == 1
    err = capsys.readouterr().err
    assert "outside >=3.11,<3.15" in err
    assert ".".join(str(part) for part in version) in err


def test_doctor_fails_on_python_315(capsys: pytest.CaptureFixture[str]) -> None:
    code = run_doctor(version=(3, 15, 0), checks=[lambda: _check_python((3, 15, 0))])
    assert code == 1
    err = capsys.readouterr().err
    assert "3.15.0" in err
    assert ">=3.11,<3.15" in err
    assert unsupported_python_message((3, 15, 0)) in err


def test_doctor_passes_on_supported_python(capsys: pytest.CaptureFixture[str]) -> None:
    code = run_doctor(version=(3, 12, 9), checks=[lambda: _check_python((3, 12, 9))])
    assert code == 0
    out = capsys.readouterr().out
    assert '"ok": true' in out
    assert "3.12.9" in out


def test_running_interpreter_is_inside_the_nb_range() -> None:
    assert interpreter_supported(tuple(sys.version_info[:3]))
