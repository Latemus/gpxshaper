"""CLI: python -m gpxshaper --lat 61.4978 --lon 23.7610 --distance 21.1 --shape heart"""
import argparse
import datetime as dt
import sys
import time
from pathlib import Path

import numpy as np

from .export import route_latlon, template_latlon, write_run
from .fit import ShapeFitter
from .geocode import geocode
from .osm import load_graph
from .shapes import get_shape


def main():
    ap = argparse.ArgumentParser(description="Generate shaped running/cycling routes from OSM data.")
    loc = ap.add_argument_group("location (pick one; default: central Tampere)")
    loc.add_argument("--address", help='street address, e.g. "Hämeenkatu 1, Tampere"')
    loc.add_argument("--postcode", help="postal code, e.g. 33100")
    loc.add_argument("--country", default="fi", help="country code for address/postcode lookup")
    loc.add_argument("--lat", type=float, default=61.4978, help="latitude")
    loc.add_argument("--lon", type=float, default=23.7610, help="longitude")
    ap.add_argument("--distance", type=float, default=21.1, help="target distance in km")
    ap.add_argument("--shape", default="heart", help="heart | circle | star")
    ap.add_argument("--profile", default="run", choices=["run", "bike"])
    ap.add_argument("--laps", default="1,2,3",
                    help="run the distance as N laps of a smaller shape; give a list (e.g. 1,2,3) to compare")
    ap.add_argument("--max-center-km", "--search-radius", dest="max_center_km", type=float, default=4.0,
                    help="max distance (km) from the location to the shape's centre")
    ap.add_argument("--avoid", action="append", default=[], metavar="PLACE:KM",
                    help='keep out of a circle, e.g. "Keskusta, Tampere:1.5" or "61.4978,23.7610:1.5"; repeatable')
    ap.add_argument("--signal-penalty", type=float, default=1000,
                    help="extra cost (metres) per traffic light passed; 0 = ignore traffic lights")
    ap.add_argument("--smooth", type=float, default=2.0,
                    help="how strongly to prefer paths running along the outline (0 = off)")
    ap.add_argument("--corridor", type=float, default=25,
                    help="metres the route may stray from the outline before cost rises steeply")
    ap.add_argument("--rotations", default="-20,-10,0,10,20", help="rotations to try, degrees")
    ap.add_argument("--candidates", type=int, default=10, help="placements to route fully")
    ap.add_argument("--top", type=int, default=5, help="results to output")
    ap.add_argument("--anchors", type=int, default=32, help="anchor points along the shape")
    ap.add_argument("--out", default="out", help="output directory")
    args = ap.parse_args()

    t0 = time.time()
    place_name = f"{args.lat:.4f}, {args.lon:.4f}"
    if args.address or args.postcode:
        args.lat, args.lon, full_name = geocode(args.address, args.postcode, args.country)
        print(f"[0/4] Location: {full_name} ({args.lat:.5f}, {args.lon:.5f})")
        place_name = ", ".join(full_name.split(", ")[:3])
    avoid = []
    for spec in args.avoid:
        where, _, km = spec.rpartition(":")
        if not where:
            raise SystemExit(f"--avoid needs PLACE:KM, got {spec!r}")
        try:
            a_lat, a_lon = (float(v) for v in where.split(","))
            a_name = where
        except ValueError:
            a_lat, a_lon, a_full = geocode(where, None, args.country)
            a_name = ", ".join(a_full.split(", ")[:2])
        avoid.append({"latlon": [a_lat, a_lon], "radius_m": float(km) * 1000, "name": a_name})
        print(f"      avoiding {float(km):g} km around {a_name} ({a_lat:.5f}, {a_lon:.5f})")
    target = args.distance * 1000
    laps_options = sorted({int(x) for x in str(args.laps).split(",")})
    template = get_shape(args.shape)
    scale_factors = [1.08, 1.18, 1.3]  # routed paths are longer than the ideal outline
    max_r = float(np.linalg.norm(template, axis=1).max()) * target / min(laps_options) / min(scale_factors)
    # round up to whole km so nearby runs reuse the cached download
    data_radius = int(np.ceil((args.max_center_km * 1000 + max_r * 1.15 + 500) / 1000) * 1000)

    print(f"[1/4] Loading OSM network ({args.profile}, radius {data_radius / 1000:.1f} km)")
    G, proj, signals = load_graph(args.lat, args.lon, data_radius, args.profile,
                                  avoid=[(*a["latlon"], a["radius_m"]) for a in avoid])
    n_sig = sum(1 for _, d in G.nodes(data=True) if d["signal"])
    print(f"      {G.number_of_nodes():,} nodes, {G.number_of_edges():,} edges, "
          f"{len(signals):,} traffic lights")

    fitter = ShapeFitter(G, template, target, n_anchors=args.anchors, deviation_m=args.corridor,
                         smooth=args.smooth, signal_penalty_m=args.signal_penalty)
    rotations = [float(r) for r in args.rotations.split(",")]
    grid = max(100.0, args.max_center_km * 1000 / 12)

    results = []  # (laps, candidate)
    n_routed = 0
    for laps in laps_options:
        fitter.target = target / laps
        label = f"{laps} lap{'s' if laps > 1 else ''} x {fitter.target / 1000:.2f} km"
        print(f"[2/4] {label}: coarse placement search")
        cands = fitter.coarse_search(args.max_center_km * 1000, grid, rotations, scale_factors)
        width0 = fitter.width_of(cands[0])
        picks = fitter.pick_distinct(cands, args.candidates, min_sep=width0 * 0.2)
        print(f"      {len(cands):,} placements scored, routing the best {len(picks)}")
        print(f"[3/4] {label}: routing and fitting to target distance")
        for i, c in enumerate(picks, 1):
            r = fitter.refine(c)
            r.width = fitter.width_of(r)
            results.append((laps, r))
            n_routed += 1
            print(f"      {i:2d}/{len(picks)}  {r.length / 1000:6.2f} km  shape err {r.shape_err:5.0f} m"
                  f" ({r.shape_err_rel * 100:.1f}%)  reuse {r.repeat * 100:4.1f}%  lights {r.signals:2d}"
                  f"  turns/km {r.turns_per_km:4.1f}  score {r.score:.3f}")

    # best of each lap count first, then the rest by score
    results.sort(key=lambda lr: lr[1].score)
    chosen = []
    for laps in laps_options:
        best = next((lr for lr in results if lr[0] == laps), None)
        if best:
            chosen.append(best)
    chosen += [lr for lr in results if all(lr[1] is not c[1] for c in chosen)]
    chosen = sorted(chosen[: max(args.top, len(laps_options))], key=lambda lr: lr[1].score)

    print("[4/4] Writing output")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.gpx"):  # loose files from older versions
        old.unlink()
    now = dt.datetime.now()
    run_id = now.strftime("%Y%m%d-%H%M%S")
    gpx_files = {}
    items = []
    for i, (laps, r) in enumerate(chosen, 1):
        lap = route_latlon(G, r)
        full = lap + lap[1:] * (laps - 1)
        gpx_name = f"{args.shape}_{args.distance:g}km_{laps}lap_{i}.gpx"
        gpx_files[gpx_name] = full
        items.append({
            "route": lap, "template": template_latlon(proj, r), "gpx": gpx_name, "laps": laps,
            "lap_km": r.length / 1000, "length_km": r.length * laps / 1000, "shape_err": r.shape_err,
            "shape_err_rel": r.shape_err_rel, "repeat": r.repeat, "width": r.width,
            "center": list(proj.to_latlon(r.cx, r.cy)), "center_dist": float(np.hypot(r.cx, r.cy)),
            "signals": r.signals * laps, "turns_per_km": r.turns_per_km,
            "signal_pts": [[G.nodes[b]["lat"], G.nodes[b]["lon"]] for a, b in zip(r.nodes, r.nodes[1:])
                           if G.nodes[b]["signal"] and not G.nodes[a]["signal"]],
        })
    settings = {
        "location": place_name, "lat": args.lat, "lon": args.lon,
        "distance_km": args.distance, "shape": args.shape, "profile": args.profile,
        "laps": laps_options, "max_center_km": args.max_center_km,
        "avoid": [{"name": a["name"], "latlon": a["latlon"], "radius_km": a["radius_m"] / 1000} for a in avoid],
        "signal_penalty": args.signal_penalty, "smooth": args.smooth, "corridor": args.corridor,
        "rotations": args.rotations, "candidates": args.candidates, "top": args.top, "anchors": args.anchors,
    }
    run = {
        "id": run_id, "created": now.isoformat(timespec="seconds"),
        "title": f"{args.shape.title()} · {args.distance:g} km · {args.profile}",
        "command": "python -m gpxshaper " + " ".join(
            f'"{a}"' if " " in a else a for a in sys.argv[1:]),
        "settings": settings, "duration_s": round(time.time() - t0), "n_routed": n_routed,
        "origin": {"latlon": [args.lat, args.lon], "radius_m": args.max_center_km * 1000,
                   "name": place_name, "avoid": avoid},
        "results": items,
    }
    html = write_run(out, run, gpx_files)
    print(f"Done in {time.time() - t0:.0f} s -> {html.resolve()}")


if __name__ == "__main__":
    main()
