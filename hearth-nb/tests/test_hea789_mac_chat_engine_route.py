"""HEA-789 verifies Mac chat delivery at the authenticated Unix socket."""

import asyncio

from hearth_nb_dev.eval.agent_entry import run_mac_chat_engine_route_scenario


def test_mac_chat_socket_refuses_replays_isolates_replies_and_stops_on_disconnect(tmp_path):
    asyncio.run(run_mac_chat_engine_route_scenario(tmp_path, "Write a short greeting for a fictional robot."))
