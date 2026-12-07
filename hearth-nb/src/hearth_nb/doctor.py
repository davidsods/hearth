"""Health check for the hearth-nb interpreter (`python -m hearth_nb doctor`)."""

from __future__ import annotations

import json
import sys

from hearth_nb.python_runtime import require_supported_python


def run_doctor(version: tuple[int, ...] | None = None) -> int:
    """Fail loudly when venv-nb's Python is outside >=3.11,<3.15."""
    ver = tuple(version) if version is not None else tuple(sys.version_info[:3])
    try:
        require_supported_python(ver)
    except SystemExit:
        return 1
    text = ".".join(str(part) for part in ver[:3])
    payload = {
        "ok": True,
        "checks": [
            {
                "name": "python",
                "ok": True,
                "detail": f"venv-nb Python {text} is within >=3.11,<3.15.",
            }
        ],
    }
    json.dump(payload, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0
