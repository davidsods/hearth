"""Private browser sign-in inventory through the real chat entry point."""

import pytest

from hearth_nb_dev.eval.browser_profile_fixture import probe_site_inventory_chat


@pytest.mark.asyncio
async def test_typed_owner_can_list_browser_sign_ins_privately():
    checks = await probe_site_inventory_chat("Which sites are you signed in to?")
    assert not [contract for contract, passed in checks.items() if not passed]
