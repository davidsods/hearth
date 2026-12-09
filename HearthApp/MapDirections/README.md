# MapKit directions CLI (HEA-93)

Build the `mapkit-directions` helper (JSON stdin/stdout):

```bash
bash scripts/lib/build-mapkit-directions.sh
```

The binary lands in `~/.hearth/mapkit-directions` (override with `HEARTH_MAPKIT_OUT`).
Point hearth-nb at it with `HEARTH_MAPKIT_DIRECTIONS_BIN` when needed.

Request/response shapes are defined in `MapDirectionsContract.swift` and covered by `HearthTests/MapDirectionsContractTests.swift`.