"""Regression at the scheduler's process-shared composer marker boundary."""

import asyncio

from hearth_nb_dev.eval.agent_entry import run_mac_composer_idle_scenario


def test_composer_edit_interrupts_background_and_draft_clear_extends_cooldown(tmp_path):
    asyncio.run(run_mac_composer_idle_scenario(tmp_path))
