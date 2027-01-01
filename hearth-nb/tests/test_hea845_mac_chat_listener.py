"""Exercise Mac chat through the engine's owned Unix listener."""

import asyncio

from hearth_nb_dev.eval.agent_entry import run_mac_chat_engine_route_scenario


def test_mac_chat_listener_authenticates_routes_and_closes_with_engine(tmp_path):
    asyncio.run(run_mac_chat_engine_route_scenario(
        tmp_path, "Write a short greeting for a fictional robot.", production_listener=True,
    ))
