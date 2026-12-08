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


@pytest.fixture(autouse=True)
def _reset_hearth_store_caches_between_tests() -> None:
    from hearth_nb.action_journal import reset_journal_store_for_tests
    from hearth_nb.lists.runtime import reset_lists_store_for_tests
    from hearth_nb.send.delivery_approval import reset_send_delivery_tokens_for_tests
    from hearth_nb.send.sent_keys import reset_sent_keys_for_tests
    from hearth_nb.store.db import reset_hearth_db_cache_for_tests

    reset_hearth_db_cache_for_tests()
    reset_lists_store_for_tests()
    reset_journal_store_for_tests()
    reset_send_delivery_tokens_for_tests()
    reset_sent_keys_for_tests()
    yield
    reset_hearth_db_cache_for_tests()
    reset_lists_store_for_tests()
    reset_journal_store_for_tests()
    reset_send_delivery_tokens_for_tests()
    reset_sent_keys_for_tests()