"""Prove the opt-in 1Password path through the real approval bridge."""

import logging

import pytest
from hearth_nb_dev.eval.password_manager_fixture import (
    DIAGNOSTIC,
    PASSWORD,
    REFERENCE,
    run_password_manager_fixture,
)

_SETUP = (
    "Install the 1Password CLI (op), then sign in or connect it to the 1Password desktop app. "
    "Request a new approval to try again."
)


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("success", "Got your login for example.com"),
        ("denied", "Cancelled. The password manager was not contacted."),
        ("missing", _SETUP),
        ("signed-out", _SETUP),
        ("reconfigured", "The password lookup configuration changed. Request a new approval to try again."),
    ],
)
def test_op_password_read_is_bound_to_delivered_approval(tmp_path, caplog, capfd, scenario, expected):
    caplog.set_level(logging.DEBUG)
    assert run_password_manager_fixture(tmp_path, scenario) == expected
    output = capfd.readouterr()
    for private in (PASSWORD.strip(), DIAGNOSTIC, REFERENCE):
        assert all(private not in surface for surface in (output.out, output.err, caplog.text))
