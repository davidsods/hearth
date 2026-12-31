"""HEA-765: Apple Reminders listing requires a saved connection and read access."""

import asyncio


def test_apple_reminders_listing_requires_a_saved_connection(tmp_path, monkeypatch):
    from hearth_nb_dev.eval.connection_scope_fixture import run_connection_scope_fixture

    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    reply = asyncio.run(run_connection_scope_fixture(tmp_path, {"source": "reminders"}))

    assert reply == "Your open Apple Reminders:\n- Water the synthetic basil"
