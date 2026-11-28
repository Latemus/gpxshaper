"""The route search, shared by the CLI and the local web server."""
import datetime as dt
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np

from . import elevation
from .export import route_latlon, template_latlon, write_run
from .fit import ShapeFitter
from .geocode import geocode
from .osm import load_graph
from .shapes import SHAPES, get_shape

DEFAULTS = {
    "address": None, "postcode": None, "country": "fi",
    "lat": 61.4978, "lon": 23.7610,
    "distance": 21.1, "shape": "heart", "profile": "run",
    "laps": [1, 2, 3], "max_center_km": 4.0,
    "avoid": [],            # [{"place": str} or {"lat","lon"}, + "radius_km"]
    "signal_penalty": 1000.0, "smooth": 2.0, "corridor": 25.0,
    "rotations": "-20,-10,0,10,20", "candidates": 10, "top": 5, "anchors": 24,
}


class Cancelled(Exception):
    pass


class GraphCache:
    """Keeps the most recently built networks in memory (server use)."""

    def __init__(self, size: int = 2):
        self.size, self.items = size, OrderedDict()

    def get(self, key, build):
        if key in self.items:
            self.items.move_to_end(key)
            return self.items[key]
        value = build()
        self.items[key] = value
        while len(self.items) > self.size:
            self.items.popitem(last=False)
        return value


def normalise(params: dict) -> dict:
    """Fill defaults and coerce types; raises ValueError on bad input."""
    p = {**DEFAULTS, **{k: v for k, v in params.items() if v is not None and v != ""}}
    for k in ("lat", "lon", "distance", "max_center_km", "signal_penalty", "smooth", "corridor"):
        p[k] = float(p[k])
    for k in ("candidates", "top", "anchors"):
        p[k] = int(p[k])
    if isinstance(p["laps"], str):
        p["laps"] = [int(x) for x in p["laps"].split(",") if x.strip()]
    p["laps"] = sorted({int(x) for x in p["laps"]})
    if not p["laps"] or min(p["laps"]) < 1:
        raise ValueError("laps must be one or more positive whole numbers")
    if p["shape"] not in SHAPES:
        raise ValueError(f"unknown shape {p['shape']!r}")
    if p["profile"] not in ("run", "bike"):
        raise ValueError("profile must be run or bike")
    if not 0.5 <= p["distance"] <= 300:
        raise ValueError("distance must be between 0.5 and 300 km")
    if not 0 <= p["max_center_km"] <= 30:
        raise ValueError("max_center_km must be between 0 and 30")
    [float(r) for r in str(p["rotations"]).split(",")]
    return p


def parse_avoid_spec(spec: str) -> dict:
    """CLI form "PLACE:KM" or "LAT,LON:KM" -> avoid dict."""
    where, _, km = spec.rpartition(":")
    if not where:
        raise ValueError(f"avoid needs PLACE:KM, got {spec!r}")
    try:
        lat, lon = (float(v) for v in where.split(","))
        return {"lat": lat, "lon": lon, "radius_km": float(km)}
    except ValueError:
        return {"place": where, "radius_km": float(km)}


def to_command(p: dict) -> str:
    """Equivalent CLI command for a parameter set."""
    q = lambda s: f'"{s}"' if any(c in str(s) for c in ' ,;') else str(s)
    parts = ["python -m gpxshaper"]
    if p.get("postcode"):
        parts += ["--postcode", q(p["postcode"])]
    elif p.get("address"):
        parts += ["--address", q(p["address"])]
    else:
        parts += ["--lat", f"{p['lat']:.5f}", "--lon", f"{p['lon']:.5f}"]
    for k in ("distance", "shape", "profile"):
        parts += [f"--{k}", q(p[k] if not isinstance(p[k], float) else f"{p[k]:g}")]
    parts += ["--laps", ",".join(map(str, p["laps"])), "--max-center-km", f"{p['max_center_km']:g}"]
    for a in p["avoid"]:
        where = a.get("place") or f"{a['lat']:.5f},{a['lon']:.5f}"
        parts += ["--avoid", f'"{where}:{a["radius_km"]:g}"']
    for k in ("signal_penalty", "smooth", "corridor"):
        if p[k] != DEFAULTS[k]:
            parts += [f"--{k.replace('_', '-')}", f"{p[k]:g}"]
    for k in ("candidates", "top", "anchors", "rotations"):
        if p[k] != DEFAULTS[k]:
            parts += [f"--{k}", q(p[k])]
    return " ".join(parts)


def run_search(params: dict, out: Path, progress=None, should_cancel=None,
               graph_cache: GraphCache = None) -> dict:
    """Run one search and store it under out/runs/. Returns the run dict.

    progress(fraction 0..1, message) is called as work advances;
    should_cancel() is polled between steps and aborts with Cancelled."""
    say = progress or (lambda f, m: print(f"[{f * 100:3.0f}%] {m}"))
    check = should_cancel or (lambda: False)

    def step(f, msg):
        if check():
            raise Cancelled()
        say(f, msg)

    t0 = time.time()
    p = normalise(params)
    place_name = f"{p['lat']:.4f}, {p['lon']:.4f}"
    if p["address"] or p["postcode"]:
        step(0.0, "Looking up location")
        p["lat"], p["lon"], full = geocode(p["address"], p["postcode"], p["country"])
        place_name = ", ".join(full.split(", ")[:3])
        say(0.01, f"Location: {full}")

    avoid = []
    for a in p["avoid"]:
        a = parse_avoid_spec(a) if isinstance(a, str) else a
        if a.get("place"):
            step(0.01, f"Looking up avoided area {a['place']}")
            lat, lon, full = geocode(a["place"], None, p["country"])
            name = ", ".join(full.split(", ")[:2])
        else:
            lat, lon, name = float(a["lat"]), float(a["lon"]), a.get("name") or f"{float(a['lat']):.4f}, {float(a['lon']):.4f}"
        avoid.append({"latlon": [lat, lon], "radius_m": float(a["radius_km"]) * 1000, "name": name})

    target = p["distance"] * 1000
    template = get_shape(p["shape"])
    scale_factors = [1.08, 1.18, 1.3]  # routed paths are longer than the ideal outline
    max_r = float(np.linalg.norm(template, axis=1).max()) * target / min(p["laps"]) / min(scale_factors)
    # round up to whole km so nearby searches reuse the cached download
    data_radius = int(np.ceil((p["max_center_km"] * 1000 + max_r * 1.15 + 500) / 1000) * 1000)

    step(0.02, f"Loading map data ({p['profile']}, {data_radius / 1000:.0f} km radius) - "
               "first search in a new area downloads it and can take a few minutes")
    avoid_t = tuple((*a["latlon"], a["radius_m"]) for a in avoid)

    def build():
        G, proj, signals = load_graph(p["lat"], p["lon"], data_radius, p["profile"], avoid=list(avoid_t))
        return G, proj, signals, {}
    key = (round(p["lat"], 5), round(p["lon"], 5), data_radius, p["profile"], avoid_t)
    G, proj, signals, fitters = (graph_cache.get(key, build) if graph_cache else build())
    say(0.10, f"Map loaded: {G.number_of_nodes():,} path nodes, {len(signals):,} traffic lights")

    fkey = (p["shape"], p["anchors"], p["corridor"], p["smooth"], p["signal_penalty"])
    if fkey not in fitters:
        step(0.10, "Indexing paths")
        fitters[fkey] = ShapeFitter(G, template, target, n_anchors=p["anchors"], deviation_m=p["corridor"],
                                    smooth=p["smooth"], signal_penalty_m=p["signal_penalty"])
    fitter = fitters[fkey]
    rotations = [float(r) for r in str(p["rotations"]).split(",")]
    grid = max(100.0, p["max_center_km"] * 1000 / 12)

    results, n_routed = [], 0
    total = len(p["laps"]) * p["candidates"]
    for laps in p["laps"]:
        fitter.target = target / laps
        label = f"{laps} lap{'s' if laps > 1 else ''} x {fitter.target / 1000:.2f} km"
        step(0.12 + 0.86 * n_routed / total, f"{label}: searching placements")
        cands = fitter.coarse_search(p["max_center_km"] * 1000, grid, rotations, scale_factors)
        picks = fitter.pick_distinct(cands, p["candidates"], min_sep=fitter.width_of(cands[0]) * 0.2)
        for i, c in enumerate(picks, 1):
            step(0.12 + 0.86 * n_routed / total, f"{label}: routing candidate {i}/{len(picks)}")
            r = fitter.refine(c)
            r.width = fitter.width_of(r)
            results.append((laps, r))
            n_routed += 1
        n_routed += p["candidates"] - len(picks)  # keep the progress bar honest

    # best of each lap count first, then the rest by score
    results.sort(key=lambda lr: lr[1].score)
    chosen = [next(lr for lr in results if lr[0] == laps) for laps in p["laps"]
              if any(lr[0] == laps for lr in results)]
    chosen += [lr for lr in results if all(lr[1] is not c[1] for c in chosen)]
    chosen = sorted(chosen[: max(p["top"], len(p["laps"]))], key=lambda lr: lr[1].score)

    now = dt.datetime.now()
    gpx_files, items = {}, []
    elev_error, elev_notes = None, []
    for i, (laps, r) in enumerate(chosen, 1):
        lap = route_latlon(G, r)
        gpx_name = f"{p['shape']}_{p['distance']:g}km_{laps}lap_{i}.gpx"
        ele_info, lap_ele = None, None
        if elev_error is None:
            step(0.95 + 0.04 * (i - 1) / len(chosen), f"Fetching elevation for route {i}/{len(chosen)}")
            try:
                ele_info, lap_ele = elevation.profile(lap, elev_notes)
                if elev_notes and i == 1:
                    say(0.96, f"Elevation from Open-Meteo: {elev_notes[0]}")
            except Exception as e:  # elevation is a nice-to-have; keep the routes
                elev_error = str(e)
                say(0.97, f"Elevation unavailable ({e}); continuing without it")
        full = lap + lap[1:] * (laps - 1)
        full_ele = lap_ele + lap_ele[1:] * (laps - 1) if lap_ele else None
        gpx_files[gpx_name] = (full, full_ele)
        items.append({
            "elevation": ele_info,
            "gain_m": ele_info["gain_m"] * laps if ele_info else None,
            "route": lap, "template": template_latlon(proj, r), "gpx": gpx_name, "laps": laps,
            "lap_km": r.length / 1000, "length_km": r.length * laps / 1000, "shape_err": r.shape_err,
            "shape_err_rel": r.shape_err_rel, "repeat": r.repeat, "width": r.width,
            "center": [float(v) for v in proj.to_latlon(r.cx, r.cy)],
            "center_dist": float(np.hypot(r.cx, r.cy)),
            "signals": r.signals * laps, "turns_per_km": r.turns_per_km,
            "signal_pts": [[G.nodes[b]["lat"], G.nodes[b]["lon"]] for a, b in zip(r.nodes, r.nodes[1:])
                           if G.nodes[b]["signal"] and not G.nodes[a]["signal"]],
        })

    step(0.99, "Saving results")
    settings = {
        "location": place_name, "lat": p["lat"], "lon": p["lon"],
        "address": p["address"], "postcode": p["postcode"], "country": p["country"],
        "distance_km": p["distance"], "shape": p["shape"], "profile": p["profile"],
        "laps": p["laps"], "max_center_km": p["max_center_km"],
        "avoid": [{"name": a["name"], "latlon": a["latlon"], "radius_km": a["radius_m"] / 1000} for a in avoid],
        "signal_penalty": p["signal_penalty"], "smooth": p["smooth"], "corridor": p["corridor"],
        "rotations": p["rotations"], "candidates": p["candidates"], "top": p["top"], "anchors": p["anchors"],
    }
    run_id = now.strftime("%Y%m%d-%H%M%S")
    while (out / "runs" / run_id).exists():  # two searches in the same second
        run_id += "b"
    run = {
        "id": run_id, "created": now.isoformat(timespec="seconds"),
        "title": f"{p['shape'].title()} · {p['distance']:g} km · {p['profile']}",
        "command": to_command(p), "settings": settings,
        "duration_s": round(time.time() - t0), "n_routed": len(results),
        "origin": {"latlon": [p["lat"], p["lon"]], "radius_m": p["max_center_km"] * 1000,
                   "name": place_name, "avoid": avoid},
        "results": items,
    }
    write_run(out, run, gpx_files)
    say(1.0, f"Done in {run['duration_s']} s")
    return run
