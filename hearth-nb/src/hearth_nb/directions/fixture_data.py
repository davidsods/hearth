"""Hermetic travel-time fixtures for tests and eval (HEA-93)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FixtureTrip:
    destination_key: str
    eta_minutes: int
    distance_miles: float
    route_summary: str
    origin: str = "123 Home St, San Francisco, CA"


FIXTURE_TRIPS: tuple[FixtureTrip, ...] = (
    FixtureTrip("sfo", 28, 14.2, "US-101 S to I-380 W"),
    FixtureTrip("san francisco international airport", 28, 14.2, "US-101 S to I-380 W"),
    FixtureTrip("golden gate bridge", 22, 5.8, "Lombard St to US-101 N"),
    FixtureTrip("stanford university", 35, 32.0, "I-280 S toward Palo Alto"),
    FixtureTrip("whole foods market mission", 12, 2.1, "Mission St local"),
)

FIXTURE_NEARBY: dict[str, tuple[str, float, str]] = {
    "pharmacy": ("CVS Pharmacy, 498 Castro St", 0.4, "0.4 mi on Castro St"),
    "drugstore": ("CVS Pharmacy, 498 Castro St", 0.4, "0.4 mi on Castro St"),
}