"""Directions provider layer tests (HEA-93, slice 2a)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from hearth_nb.directions.providers import (
    MSG_PROVIDER_FAILURE,
    MSG_UNKNOWN_PLACE,
    FakeDirectionsProvider,
    MapKitSubprocessProvider,
)


def test_fixture_substring_destination_not_resolved() -> None:
    provider = FakeDirectionsProvider()
    result = provider.travel(
        origin="home",
        destination="international airport",
        mode="driving",
        depart_at=None,
    )
    assert result.status == "unknown_place"
    assert result.message == MSG_UNKNOWN_PLACE


def test_production_backend_off_macos_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    provider = MapKitSubprocessProvider()
    with pytest.raises(OSError):
        provider.travel(
            origin="123 Home St",
            destination="SFO",
            mode="driving",
            depart_at=None,
        )


def test_mapkit_nonzero_exit_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess(
            args=["mapkit-directions"],
            returncode=1,
            stdout="",
            stderr="",
        ),
    )
    with pytest.raises(OSError):
        MapKitSubprocessProvider().travel(
            origin="123 Home St",
            destination="SFO",
            mode="driving",
            depart_at=None,
        )


def test_fake_provider_failure_has_no_eta() -> None:
    result = FakeDirectionsProvider(fail=True).travel(
        origin="home",
        destination="SFO",
        mode="driving",
        depart_at=None,
    )
    assert result.status == "error"
    assert result.message == MSG_PROVIDER_FAILURE
    assert result.eta_minutes is None
