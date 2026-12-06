"""Shared test paths: repo root on sys.path for ``tests.e2e.fake_ollama``."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "acceptance: hearth-nb use-case acceptance suite (HEA-182)",
    )


_ROOT = Path(__file__).resolve().parents[2]
_TESTS = Path(__file__).resolve().parent
for path in (_ROOT, _TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


@pytest.fixture(autouse=True)
def _clear_egress_audit_session_after_test() -> None:
    yield
    from hearth_nb.egress_logger import clear_egress_audit_session

    clear_egress_audit_session()