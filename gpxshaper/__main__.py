"""CLI.

    python -m gpxshaper --postcode 33720 --distance 21.1 --shape heart
    python -m gpxshaper serve            # interactive web page on localhost
"""
import argparse
import sys
from pathlib import Path

from .pipeline import DEFAULTS, parse_avoid_spec, run_search


def search_cli(argv):
    D = DEFAULTS
    ap = argparse.ArgumentParser(prog="python -m gpxshaper",
                                 description="Generate shaped running/cycling routes from OSM data. "
                                             "Use 'python -m gpxshaper serve' for the interactive page.")
    loc = ap.add_argument_group("location (pick one; default: central Tampere)")
    loc.add_argument("--address", help='street address, e.g. "Hämeenkatu 1, Tampere"')
    loc.add_argument("--postcode", help="postal code, e.g. 33100")
    loc.add_argument("--country", default=D["country"], help="country code for address/postcode lookup")
    loc.add_argument("--lat", type=float, default=D["lat"], help="latitude")
    loc.add_argument("--lon", type=float, default=D["lon"], help="longitude")
    ap.add_argument("--distance", type=float, default=D["distance"], help="target distance in km")
    ap.add_argument("--shape", default=D["shape"], help="heart | circle | star")
    ap.add_argument("--profile", default=D["profile"], choices=["run", "bike"])
    ap.add_argument("--laps", default=",".join(map(str, D["laps"])),
                    help="run the distance as N laps of a smaller shape; give a list (e.g. 1,2,3) to compare")
    ap.add_argument("--max-center-km", "--search-radius", dest="max_center_km", type=float,
                    default=D["max_center_km"], help="max distance (km) from the location to the shape's centre")
    ap.add_argument("--avoid", action="append", default=[], metavar="PLACE:KM",
                    help='keep out of a circle, e.g. "Keskustori, Tampere:1.5" or "61.4978,23.7610:1.5"; repeatable')
    ap.add_argument("--signal-penalty", type=float, default=D["signal_penalty"],
                    help="extra cost (metres) per traffic light passed; 0 = ignore traffic lights")
    ap.add_argument("--smooth", type=float, default=D["smooth"],
                    help="how strongly to prefer paths running along the outline (0 = off)")
    ap.add_argument("--corridor", type=float, default=D["corridor"],
                    help="metres the route may stray from the outline before cost rises steeply")
    ap.add_argument("--rotations", default=D["rotations"], help="rotations to try, degrees")
    ap.add_argument("--candidates", type=int, default=D["candidates"], help="placements to route per lap count")
    ap.add_argument("--top", type=int, default=D["top"], help="results to keep")
    ap.add_argument("--anchors", type=int, default=D["anchors"], help="anchor points along the shape")
    ap.add_argument("--out", default="out", help="output directory")
    args = ap.parse_args(argv)

    params = {k: v for k, v in vars(args).items() if k != "out"}
    try:
        params["avoid"] = [parse_avoid_spec(s) for s in args.avoid]
    except ValueError as e:
        ap.error(str(e))
    run = run_search(params, Path(args.out))
    for i, c in enumerate(run["results"], 1):
        print(f"  #{i}  {c['length_km']:6.2f} km  {c['laps']} lap(s)  shape err {c['shape_err']:4.0f} m "
              f"({c['shape_err_rel'] * 100:.1f}%)  reuse {c['repeat'] * 100:3.0f}%  lights {c['signals']}"
              + (f"  gain {c['gain_m']:.0f} m" if c.get("gain_m") is not None else ""))
    print(f"Saved run {run['id']} -> {(Path(args.out) / 'index.html').resolve()}")


def serve_cli(argv):
    ap = argparse.ArgumentParser(prog="python -m gpxshaper serve",
                                 description="Start the interactive route finder on localhost.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--out", default="out", help="output directory (run history)")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser window")
    args = ap.parse_args(argv)
    from .server import serve
    serve(Path(args.out), args.port, open_browser=not args.no_browser)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        serve_cli(sys.argv[2:])
    else:
        search_cli(sys.argv[1:])


if __name__ == "__main__":
    main()
