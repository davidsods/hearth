"""Apple Maps directions URLs (stdlib only)."""

from __future__ import annotations

from urllib.parse import quote

_MODE_DIRFLG = {
    "driving": "d",
    "drive": "d",
    "car": "d",
    "walking": "w",
    "walk": "w",
    "transit": "r",
    "public_transit": "r",
}


def normalize_travel_mode(mode: str) -> str:
    key = (mode or "driving").strip().lower().replace("-", "_").replace(" ", "_")
    if key in {"d", "w", "r"}:
        return {"d": "driving", "w": "walking", "r": "transit"}[key]
    if key not in _MODE_DIRFLG:
        raise ValueError(f"unsupported travel mode {mode!r}")
    if key in {"drive", "car"}:
        return "driving"
    if key == "walk":
        return "walking"
    return key if key in {"driving", "walking", "transit"} else key


def dirflg_for_mode(mode: str) -> str:
    canonical = normalize_travel_mode(mode)
    return _MODE_DIRFLG[canonical]


def apple_maps_directions_url(
    *,
    destination: str,
    origin: str | None = None,
    mode: str = "driving",
) -> str:
    dest = (destination or "").strip()
    if not dest:
        raise ValueError("destination is required")
    parts = ["https://maps.apple.com/?"]
    query: list[str] = [f"daddr={quote(dest, safe='')}"]
    if origin and origin.strip():
        query.append(f"saddr={quote(origin.strip(), safe='')}")
    query.append(f"dirflg={dirflg_for_mode(mode)}")
    return parts[0] + "&".join(query)