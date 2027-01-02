"""HEA-765 synthetic coverage of the native Reminders read boundary."""

from pathlib import Path

import pytest

from hearth_nb_dev.eval.connection_scope_fixture import run_connection_scope_fixture


@pytest.mark.asyncio
async def test_apple_reminders_listing_requires_connection_and_read_access(tmp_path: Path) -> None:
    reply = await run_connection_scope_fixture(tmp_path, {"source": "reminders"})
    assert reply == "Open Apple Reminders:\n- Water the synthetic basil"
