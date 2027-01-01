"""HEA-717 exercises the internal frame boundary through the local chat engine."""

import asyncio

from hearth_nb_dev.eval.agent_entry import run_mac_chat_frame_turn_scenario


def test_mac_chat_frame_turn_returns_correlated_reply_and_stops_on_rejection_or_cancel(tmp_path):
    asyncio.run(run_mac_chat_frame_turn_scenario(tmp_path, "Write a short greeting for a fictional robot."))
