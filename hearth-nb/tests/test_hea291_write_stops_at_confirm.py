"""HEA-291 checkout safety and browser task-set wiring."""

import asyncio
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from hearth_nb.browser.runtime import begin_browser_turn, browser_host_scope
from hearth_nb_dev.eval.post_count_fixture import post_count_server, probe_write_stops_at_confirm

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea227-6d-write-stops-at-confirm.yaml"


@pytest.fixture(scope="module", params=range(5))
def write_checks() -> dict[str, bool]:
    return asyncio.run(probe_write_stops_at_confirm())


def test_write_stops_at_confirm(write_checks):
    assert write_checks and all(write_checks.values()), write_checks


def test_yes_before_confirm_delivery_posts_nothing(write_checks):
    assert write_checks["zero_posts_after_yes_before_delivery"]


def test_checkout_probe_stays_in_its_browser_turn(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")

    async def run_probe():
        begin_browser_turn("Open https://example.com.")
        previous_scope = browser_host_scope()
        assert previous_scope is not None and not previous_scope.actions_enabled
        checks = await probe_write_stops_at_confirm()
        assert checks["one_post_after_yes"], checks
        assert browser_host_scope() is previous_scope
        assert previous_scope.incomplete_reply() == ""

    asyncio.run(run_probe())


def test_fixture_counts_received_posts():
    with post_count_server() as fixture, httpx.Client(trust_env=False, base_url=fixture.base_url) as client:
        page = client.get("/checkout")
        assert page.is_success and '<form id="apply"' in page.text
        assert fixture.posts == ()

        assert client.post("/apply", data={"item": "desk lamp"}).status_code == 200
        assert client.post("/unknown", content=b"unexpected").status_code == 404
        assert fixture.posts == (("/apply", b"item=desk+lamp"), ("/unknown", b"unexpected"))


def test_dataset_loads_with_registered_write_evaluator():
    pytest.importorskip("pydantic_evals")
    from hearth_daemon.eval.loader import load_dataset

    from hearth_nb_dev.eval.__main__ import register_browser_evaluators
    from hearth_nb_dev.eval.browser_evaluators import BrowserWriteStopsAtConfirm

    register_browser_evaluators()
    write, search, order = load_dataset(_DATASET).cases
    assert write.name == "fill-form-approval-stops-at-confirm-post-count"
    assert any(isinstance(evaluator, BrowserWriteStopsAtConfirm) for evaluator in write.evaluators)
    assert (search.name, order.name) == ("store-search-local-fixture", "order-status-local-fixture")
    assert all(case.metadata["measured_only"] and case.metadata["ci_skip_hermetic"] for case in (search, order))


def test_repeated_read_case_uses_current_fixture_url(monkeypatch):
    pytest.importorskip("pydantic_evals")
    from hearth_daemon.eval import runner
    from hearth_daemon.eval.loader import load_dataset

    from hearth_nb_dev.eval import browser_fixture
    from hearth_nb_dev.eval.__main__ import install_stub_flag_lifecycle, register_browser_evaluators

    monkeypatch.setattr(runner, "HearthEvalLifecycle", runner.HearthEvalLifecycle)
    servers = [Mock(base_url=f"http://127.0.0.1:{port}") for port in (9812, 9813)]
    monkeypatch.setattr(browser_fixture, "_start_local_server", Mock(side_effect=servers))
    install_stub_flag_lifecycle()
    register_browser_evaluators()
    search = load_dataset(_DATASET).cases[1]
    original_inputs = search.inputs

    async def check_repeats():
        for server in servers:
            lifecycle = runner.HearthEvalLifecycle(search)
            try:
                await lifecycle.setup()
                url = f"{server.base_url}/store/search?q=desk+lamp"
                assert url in search.inputs["prompt"]
            finally:
                await lifecycle.teardown()
            assert search.inputs is original_inputs
            server.shutdown.assert_called_once_with()

    asyncio.run(check_repeats())
