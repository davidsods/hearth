"""Python version gate for venv-nb (>=3.11, <3.15)."""

from __future__ import annotations

import sys

MIN_PYTHON = (3, 11)
MAX_PYTHON_EXCLUSIVE = (3, 15)


def interpreter_supported(version: tuple[int, ...] | None = None) -> bool:
    ver = tuple(version) if version is not None else tuple(sys.version_info[:3])
    return ver >= MIN_PYTHON and ver < MAX_PYTHON_EXCLUSIVE


def unsupported_python_message(version: tuple[int, ...]) -> str:
    text = ".".join(str(part) for part in tuple(version)[:3])
    return f"error: venv-nb Python {text} is outside >=3.11,<3.15"


def require_supported_python(version: tuple[int, ...] | None = None) -> None:
    """Exit when this interpreter cannot run hearth-nb."""
    ver = tuple(version) if version is not None else tuple(sys.version_info[:3])
    if interpreter_supported(ver):
        return
    print(unsupported_python_message(ver), file=sys.stderr)
    raise SystemExit(1)
