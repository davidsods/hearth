"""Regression at the unwired Mac chat connection boundary."""

from hearth_nb_dev.eval.agent_entry import run_mac_chat_peer_auth_scenario


def test_mac_chat_authenticates_before_reading_and_reserves_ids_across_connections():
    run_mac_chat_peer_auth_scenario("A synthetic Mac chat request")
