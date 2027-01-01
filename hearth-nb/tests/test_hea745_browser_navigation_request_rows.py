"""Regression proof for HEA-745 at the standard browser route boundary."""

import asyncio

from hearth_nb_dev.eval.browser_route_fixture import probe_browser_outbound_requests


def test_records_only_allowed_outbound_navigation_hops_before_fetch():
    checks = asyncio.run(probe_browser_outbound_requests())
    assert [name for name, passed in checks.items() if not passed] == []
