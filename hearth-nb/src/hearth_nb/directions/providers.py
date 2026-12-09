"""Directions providers (MapKit subprocess and hermetic fake) for HEA-93."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from hearth_nb.directions.fixture_data import FIXTURE_NEARBY, FIXTURE_TRIPS, FixtureTrip
from hearth_nb.directions.maps_link import normalize_travel_mode
from hearth_nb.documents.sanitize import sanitize_document_text

MSG_MAPKIT_UNAVAILABLE = (
    "I couldn't get directions from Apple Maps right now. Try again in a moment."
)
MSG_UNKNOWN_PLACE = "I'm not sure which place you mean. Can you name the city or a nearby landmark?"
MSG_PROVIDER_FAILURE = "I couldn't look up that route right now, so I don't have a travel time to give you."

_backend_override: DirectionsProvider | None = None


class DirectionsProvider(Protocol):
    def travel(
        self,
        *,
        origin: str,
        destination: str,
        mode: str,
        depart_at: str | None,
    ) -> "TravelLegResult": ...

    def nearby(
        self,
        *,
        category: str,
        origin: str,
    ) -> "NearbyPlaceResult": ...


@dataclass(frozen=True, slots=True)
class TravelLegResult:
    status: Literal["ok", "unknown_place", "error"]
    eta_minutes: int | None = None
    distance_miles: float | None = None
    route_summary: str | None = None
    place_label: str | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class NearbyPlaceResult:
    status: Literal["ok", "unknown_place", "error"]
    name: str | None = None
    distance_miles: float | None = None
    summary: str | None = None
    message: str | None = None


def reset_directions_backend_for_tests() -> None:
    global _backend_override
    _backend_override = None


def set_directions_backend_for_tests(backend: DirectionsProvider | None) -> None:
    global _backend_override
    _backend_override = backend


def _normalize_place_key(text: str) -> str:
    key = " ".join(text.strip().lower().split())
    if key.startswith("the "):
        key = key[4:]
    return key


def _sanitize_field(text: str | None) -> str | None:
    if text is None:
        return None
    cleaned = sanitize_document_text(str(text))
    return cleaned.strip() or None


def _fixture_trip(destination: str) -> FixtureTrip | None:
    key = _normalize_place_key(destination)
    matches = [
        trip
        for trip in FIXTURE_TRIPS
        if key == _normalize_place_key(trip.destination_key)
    ]
    if len(matches) == 1:
        return matches[0]
    return None


class FakeDirectionsProvider:
    """Hermetic provider for pytest and eval."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    def travel(
        self,
        *,
        origin: str,
        destination: str,
        mode: str,
        depart_at: str | None,
    ) -> TravelLegResult:
        del mode, depart_at, origin
        if self.fail:
            return TravelLegResult(status="error", message=MSG_PROVIDER_FAILURE)
        trip = _fixture_trip(destination)
        if trip is None:
            return TravelLegResult(status="unknown_place", message=MSG_UNKNOWN_PLACE)
        return TravelLegResult(
            status="ok",
            eta_minutes=trip.eta_minutes,
            distance_miles=trip.distance_miles,
            route_summary=trip.route_summary,
            place_label=destination.strip(),
        )

    def nearby(self, *, category: str, origin: str) -> NearbyPlaceResult:
        del origin
        key = _normalize_place_key(category).replace("-", " ")
        hit = FIXTURE_NEARBY.get(key)
        if not hit:
            return NearbyPlaceResult(status="unknown_place", message=MSG_UNKNOWN_PLACE)
        name, dist, summary = hit
        return NearbyPlaceResult(
            status="ok",
            name=name,
            distance_miles=dist,
            summary=summary,
        )


class MapKitSubprocessProvider:
    """Invoke Hearth MapKit CLI with JSON on stdin (macOS only)."""

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or _default_mapkit_executable()

    def travel(
        self,
        *,
        origin: str,
        destination: str,
        mode: str,
        depart_at: str | None,
    ) -> TravelLegResult:
        payload = {
            "op": "travel",
            "origin": origin,
            "destination": destination,
            "mode": normalize_travel_mode(mode),
            "depart_at": depart_at,
        }
        return _parse_travel_json(_run_mapkit_json(self.executable, payload))

    def nearby(self, *, category: str, origin: str) -> NearbyPlaceResult:
        payload = {
            "op": "nearby",
            "category": category,
            "origin": origin,
        }
        return _parse_nearby_json(_run_mapkit_json(self.executable, payload))


def _default_mapkit_executable() -> str:
    override = (os.environ.get("HEARTH_MAPKIT_DIRECTIONS_BIN") or "").strip()
    if override:
        return override
    hearth = Path.home() / ".hearth" / "mapkit-directions"
    if hearth.is_file():
        return str(hearth)
    return "mapkit-directions"


def _run_mapkit_json(executable: str, payload: dict[str, Any]) -> dict[str, Any]:
    if sys.platform != "darwin":
        raise OSError("MapKit directions require macOS")
    try:
        proc = subprocess.run(
            [executable],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError(str(exc)) from exc
    if proc.returncode != 0:
        raise OSError("mapkit helper failed")
    raw = (proc.stdout or "").strip()
    if not raw:
        raise OSError("mapkit helper returned empty output")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OSError("mapkit helper returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise OSError("mapkit helper returned non-object JSON")
    return data


def _parse_travel_json(data: dict[str, Any]) -> TravelLegResult:
    status = str(data.get("status") or "error")
    if status == "unknown_place":
        return TravelLegResult(status="unknown_place", message=MSG_UNKNOWN_PLACE)
    if status != "ok":
        msg = str(data.get("message") or MSG_PROVIDER_FAILURE)
        return TravelLegResult(status="error", message=msg)
    eta = data.get("eta_minutes")
    dist = data.get("distance_miles")
    summary = _sanitize_field(str(data.get("route_summary") or ""))
    label = _sanitize_field(str(data.get("place_label") or data.get("destination") or ""))
    return TravelLegResult(
        status="ok",
        eta_minutes=int(eta) if eta is not None else None,
        distance_miles=float(dist) if dist is not None else None,
        route_summary=summary,
        place_label=label,
    )


def _parse_nearby_json(data: dict[str, Any]) -> NearbyPlaceResult:
    status = str(data.get("status") or "error")
    if status == "unknown_place":
        return NearbyPlaceResult(status="unknown_place", message=MSG_UNKNOWN_PLACE)
    if status != "ok":
        msg = str(data.get("message") or MSG_PROVIDER_FAILURE)
        return NearbyPlaceResult(status="error", message=msg)
    return NearbyPlaceResult(
        status="ok",
        name=_sanitize_field(str(data.get("name") or "")),
        distance_miles=float(data["distance_miles"]) if data.get("distance_miles") is not None else None,
        summary=_sanitize_field(str(data.get("summary") or "")),
    )


def _directions_use_fake_env_enabled() -> bool:
    if os.environ.get("HEARTH_NB_DIRECTIONS_USE_FAKE") != "1":
        return False
    if "pytest" in sys.modules:
        return True
    return os.environ.get("HEARTH_EGRESS_EVAL_MODE") == "1"


def active_directions_backend() -> DirectionsProvider:
    if _backend_override is not None:
        return _backend_override
    if _directions_use_fake_env_enabled():
        return FakeDirectionsProvider()
    return MapKitSubprocessProvider()