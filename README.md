# gpxshaper – shaped running & cycling routes (prototype)

Generates running/cycling routes that trace a shape (heart, circle, star) on
real OpenStreetMap paths, at a target distance.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## Run

```powershell
.venv\Scripts\python -m gpxshaper --lat 61.4978 --lon 23.7610 --distance 21.1 --shape heart --anchors 24
```

Each run is stored in `out/runs/<timestamp>/` (GPX per candidate + `run.json`
with the settings and results). `out/index.html` is a map viewer for all runs:
the left panel shows the selected run's routes and settings (with the exact
command to reproduce it), and the **History** tab lists every earlier run.
Open it directly, or via a local server:
`.venv\Scripts\python -m http.server 8765 --directory out`.

### Location and centre limit

Give the location as `--address "Hämeenkatu 1, Tampere"`, `--postcode 33720`
or `--lat/--lon` (default: central Tampere). `--max-center-km 2` limits how far
the shape's centre may be from that point (default 4 km; `0` = centred exactly
on it). Addresses and postcodes are looked up with OpenStreetMap Nominatim
(free, no account) and cached in `cache/geocode.json`.

```powershell
.venv\Scripts\python -m gpxshaper --postcode 33720 --max-center-km 2 --distance 21.1
```

### Laps

By default the distance is also tried as 2 and 3 laps of a smaller shape
(`--laps 1,2,3`; e.g. `--laps 2` for only two laps). Smaller shapes need fewer
detours, so they often look cleaner. Results always include the best option for
each lap count; the map shows one lap and the GPX contains all laps.

### Avoiding areas, traffic lights, smoother edges

- `--avoid "Keskustori, Tampere:1.5"` removes every path within 1.5 km of that
  place (repeatable; also accepts `LAT,LON:KM`). Check the printed match:
  "Keskusta, Tampere" resolves to Keskusta in *Kangasala*.
  Increase `--max-center-km` if big shapes run into the avoided area.
- Traffic lights (OSM junction signals and signalled crossings) cost
  `--signal-penalty 1000` metres each when routing and count against the
  score; `0` ignores them. The map shows each light the route passes.
- `--smooth 2` prefers paths that run along the outline rather than across it,
  and `--corridor 25` is how far (m) the route may drift before the cost rises
  steeply. Lower corridor = tighter shape but more detours.

```powershell
.venv\Scripts\python -m gpxshaper --avoid "Keskustori, Tampere:1.5" --max-center-km 6 --anchors 24
```

Other options: `--profile bike`, `--country se`, `--rotations -30,0,30`,
`--candidates 20`, `--top 5`. OSM downloads are cached in `cache/`.

## How it works

1. **Network** – fetches foot (or bike) ways from Overpass and builds a graph
   with road-type cost multipliers.
2. **Coarse search** – tries thousands of placements (centre × rotation ×
   scale) and scores how much of the outline lies on existing paths.
3. **Routing** – for the best distinct placements, routes between anchor
   points on the outline; the edge cost grows quadratically with distance
   from the outline and with reuse. Out-and-back spurs are removed.
4. **Distance fit** – rescales the shape (secant steps) until the routed
   length is within 1.5 % of the target.
5. **Ranking** – shape error (relative to width) + length error + reuse.
