"""HEA-720 observes progress at the internal Mac frame boundary."""

import asyncio

from hearth_nb_dev.eval.agent_entry import run_mac_chat_step_progress_scenario


def test_mac_chat_emits_safe_steps_while_running_and_stops_at_turn_end(tmp_path):
    asyncio.run(run_mac_chat_step_progress_scenario(tmp_path, "Read about a fictional robot."))
