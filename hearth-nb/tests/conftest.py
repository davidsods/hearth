"""Shared test paths: repo root on sys.path for ``tests.e2e.fake_ollama``."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Iterator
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

# Test/eval-only helpers live in hearth-nb-dev (HEA-348). Keep imports on this checkout:
# hearth-nb/src first (hearth-nb-dev/src also ships a hearth_nb.eval shim), then
# hearth-nb-dev/src ahead of any hearth-nb-dev installed from another checkout.
_NB_SRC = str(Path(__file__).resolve().parents[1] / "src")
_DEV_SRC = _ROOT / "hearth-nb-dev" / "src"
for src in (str(_DEV_SRC), _NB_SRC):
    while src in sys.path:
        sys.path.remove(src)
sys.path.insert(0, _NB_SRC)
if _DEV_SRC.is_dir():
    sys.path.insert(1, str(_DEV_SRC))


@pytest.fixture(autouse=True)
def _mock_router_model_show(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep router tests independent of the local Ollama model metadata."""
    from hearth_nb import intent_router_ollama

    async def unavailable(native_base: str, model: str) -> None:
        return None

    intent_router_ollama._model_show_cache_clear()
    monkeypatch.setattr(intent_router_ollama, "_fetch_model_stops", unavailable)
    yield
    intent_router_ollama._model_show_cache_clear()


@pytest.fixture(autouse=True)
def _no_live_ddg_html_fallback(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The DuckDuckGo HTML last-resort search (HEA-144) must never touch the network in tests."""
    if request.module.__name__.endswith((
        "test_hea144_ddg_html_fallback", "test_hea810_duckduckgo_search_history"
    )):
        return
    from hearth_nb import web_search_runtime

    monkeypatch.setattr(web_search_runtime, "_ddg_html_fallback", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _clear_egress_audit_session_after_test() -> None:
    yield
    from hearth_nb.egress_logger import clear_egress_audit_session

    clear_egress_audit_session()


@pytest.fixture(autouse=True)
def _nb_settings_reload_on_env_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``get_settings()`` in sync when tests mutate the process environment."""
    from hearth_nb.settings import reload_settings

    _setenv = monkeypatch.setenv
    _delenv = monkeypatch.delenv

    def setenv(name: str, value: str, prepend: str | None = None) -> None:
        _setenv(name, value, prepend=prepend)
        reload_settings()

    def delenv(name: str, raising: bool = True) -> None:
        _delenv(name, raising=raising)
        reload_settings()

    monkeypatch.setenv = setenv  # type: ignore[method-assign]
    monkeypatch.delenv = delenv  # type: ignore[method-assign]
    reload_settings()
    yield
    reload_settings()


@pytest.fixture(autouse=True)
def _reset_exact_secrets_registry_between_tests() -> None:
    from hearth_nb.secret_redaction import reset_exact_secrets_for_tests

    reset_exact_secrets_for_tests()
    yield
    reset_exact_secrets_for_tests()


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


@pytest.fixture(autouse=True)
def _clear_reminder_turn_after_test() -> Iterator[None]:
    """Direct tool tests can leave a turn in the parent context of asyncio.run."""
    yield
    from hearth_nb.reminders.runtime import set_reminder_turn_context

    set_reminder_turn_context(None)


@pytest.fixture
def save_connected_folder() -> Callable[[Path], Path]:
    """Save a synthetic folder in the test's isolated Connections settings."""
    def save(folder: Path) -> Path:
        root = folder.resolve(strict=True)
        info = root.stat()
        data_dir = Path(os.environ["HEARTH_DATA_DIR"])
        data_dir.mkdir(parents=True, exist_ok=True)
        saved = data_dir / "connection-scopes.json"
        saved.write_text(json.dumps({
            "folders": [{"path": str(root), "device": info.st_dev, "inode": info.st_ino}],
        }), encoding="utf-8")
        return saved

    return save
