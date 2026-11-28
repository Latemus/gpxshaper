# gpxshaper – shaped running & cycling routes (prototype)

Generates running/cycling routes that trace a shape (heart, circle, star) on
real OpenStreetMap paths, at a target distance.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## Interactive page (recommended)

```powershell
.venv\Scripts\python -m gpxshaper serve
```

Opens http://localhost:8765/ (local only). The left panel has three tabs:

- **Search** – pick the start area (address, postal code, or click/drag the
  pin), distance, shape, run/bike, laps to compare, how far the shape's centre
  may be (blue circle), areas to avoid (by name or by clicking the map, red
  circles), how strongly to avoid traffic lights, plus advanced tuning. Press
  **Find routes** to run the search with live progress (and Cancel).
- **Routes** – the selected run's candidates on the map, GPX downloads, its
  settings and the equivalent command line. *Adjust settings & search again*
  copies the settings back into the Search tab.
- **History** – every earlier run, newest first.
- **Plan** – a regular route planner for comparing routes you have in mind
  (see below).

### Route planner (Plan tab)

Press **Draw a route** and click points on the map; a smooth curve runs
through them and the route follows it on real paths. Drag points to reshape,
click the dashed curve to insert a point, right-click a point to delete it.
Untick **Loop** for a point-to-point route. The route is re-planned a moment
after every change.

- **Length limits (optional)** – leave them empty and each route follows your
  sketch and shows its real length. With a min and/or max (e.g. **Half** =
  21.1–21.3 km) the sketch is stretched or shrunk around its start point
  (by at most 1.6×) until the route fits; the stretched sketch is shown dotted.
- **No stray loops** – the route stays in a corridor around the sketch, and
  small loops and dead-end spikes that the sketch doesn't ask for are cut out,
  so the length is the length you'll actually run.
- **Overlap** – stretches the selected route runs twice are marked with a
  dotted black line ("Run twice"), and stretches that two or more routes share
  are highlighted grey ("Shared with others").
- **Comparison** – with two or more routes, a table compares length, elevation
  gain, run-twice and shared distance, traffic lights, paved share, share on
  paths, distance on roads with traffic and how closely each follows its
  sketch; the best value in each row is green. Surface comes from OSM
  `surface` tags, and where those are missing it is guessed from the way type.
- Each route has a **GPX** download (with elevation). Plans are saved
  automatically in `out/plans/` and can be reopened from the drop-down.

The first route in a new area downloads its map data, which can take a few
minutes when the OpenStreetMap servers are busy; after that, re-planning takes
about a second.

Map data stays in memory while the server runs, so repeat searches in the same
area take seconds. Options: `--port`, `--out`, `--no-browser`.

## Command line

```powershell
.venv\Scripts\python -m gpxshaper --lat 61.4978 --lon 23.7610 --distance 21.1 --shape heart
```

Each run (from either the page or the command line) is stored in
`out/runs/<timestamp>/` (GPX per candidate + `run.json` with the settings and
results) and shows up in the page's History. `out/index.html` also works as a
read-only viewer when opened straight from disk.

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

### Elevation

Each result shows its elevation gain (total and per lap) and a small elevation
profile, and the GPX files include `<ele>` for every point. The page shows
which source a route's elevation came from.

**In Finland** elevations come from the National Land Survey of Finland
(Maanmittauslaitos) elevation model: laser-scanned bare ground on a 2 m grid
(fetched at 4 m), so the gain is reliable. It needs a free API key:

1. Register at <https://omatili.maanmittauslaitos.fi/user/new/avoimet-rajapintapalvelut?lang=en>.
2. Log in to My Account and create an API key.
3. Put it in a `.env` file in the project folder (git-ignored) as
   `mml-api-key=<your key>`, or set the `MML_API_KEY` environment variable.

Downloaded 1 km tiles are cached in `cache/mml_dem/`. Data © National Land
Survey of Finland, licensed under CC BY 4.0 – keep that credit when sharing
routes or GPX files made with it. Bridges are not part of a ground model, so a
route over a bridge may show a small dip.

**Elsewhere, or as a fallback** (no key, key rejected, service down, route
outside Finland) elevations come from the free Open-Meteo API (Copernicus DEM,
~90 m grid), cached in `cache/elevation.json`. That DEM includes tree and
building heights, so the profile is smoothed (~200 m) and climbs under 3 m are
ignored. On six test loops around Tampere it read 20–40 % lower than the
Finnish ground model, so treat it as a rough estimate. A route never mixes the
two sources. If both lookups fail, routes are still saved without elevation.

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
5. **Ranking** – shape error (relative to width) + length error + reuse +
   sharp turns + traffic lights.

Code: `pipeline.py` (the search), `planner.py` (the route planner), `server.py` (local web server + API),
`viewer.html` (the page), `fit.py`, `osm.py`, `elevation.py`, `shapes.py`, `export.py`, `geocode.py`.
