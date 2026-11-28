"""GPX and HTML (Leaflet) export."""
import json
from pathlib import Path
from xml.sax.saxutils import escape


def route_latlon(G, c):
    return [(G.nodes[n]["lat"], G.nodes[n]["lon"]) for n in c.nodes]


def template_latlon(proj, c):
    lat, lon = proj.to_latlon(c.template_xy[:, 0], c.template_xy[:, 1])
    pts = list(zip(lat.tolist(), lon.tolist()))
    return pts + pts[:1]


def write_gpx(path: Path, name: str, latlon, ele=None):
    if ele:
        pts = "\n".join(f'      <trkpt lat="{la:.7f}" lon="{lo:.7f}"><ele>{e:.1f}</ele></trkpt>'
                        for (la, lo), e in zip(latlon, ele))
    else:
        pts = "\n".join(f'      <trkpt lat="{la:.7f}" lon="{lo:.7f}"/>' for la, lo in latlon)
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="gpxshaper" '
        'xmlns="http://www.topografix.com/GPX/1/1">\n'
        f'  <trk>\n    <name>{escape(name)}</name>\n    <trkseg>\n{pts}\n'
        '    </trkseg>\n  </trk>\n</gpx>\n',
        encoding="utf-8",
    )


VIEWER = Path(__file__).resolve().parent / "viewer.html"


def _js(name: str, data) -> str:
    return f"window.{name} = " + json.dumps(data, ensure_ascii=False).replace("</", "<\\/") + ";\n"


def write_run(out: Path, run: dict, gpx_files: dict) -> Path:
    """Store one generation round in out/runs/<id>/ and refresh the history
    index and the viewer page. `gpx_files` maps file name -> (lat/lon list,
    elevation list or None)."""
    run_dir = out / "runs" / run["id"]
    run_dir.mkdir(parents=True, exist_ok=True)
    for name, (latlon, ele) in gpx_files.items():
        write_gpx(run_dir / name, name.rsplit(".", 1)[0], latlon, ele)
    (run_dir / "run.json").write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
    # .js twin so the viewer also works when opened straight from disk (file://)
    (run_dir / "run.js").write_text(_js("GPXSHAPER_RUN", run), encoding="utf-8")
    rebuild_index(out)
    (out / "index.html").write_text(VIEWER.read_text(encoding="utf-8"), encoding="utf-8")
    return out / "index.html"


def list_runs(out: Path) -> list:
    """Summaries of every stored run, newest first."""
    runs = []
    for f in (out / "runs").glob("*/run.json"):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        best = r["results"][0] if r["results"] else None
        runs.append({
            "id": r["id"], "created": r["created"], "title": r["title"],
            "settings": r["settings"], "duration_s": r.get("duration_s"),
            "n_routed": r.get("n_routed"), "n_results": len(r["results"]),
            "best": best and {k: best.get(k) for k in ("length_km", "laps", "lap_km", "shape_err_rel", "signals", "gain_m")},
        })
    runs.sort(key=lambda r: r["created"], reverse=True)
    return runs


def rebuild_index(out: Path):
    """Write the run summaries to out/runs/index.js (for opening from disk)."""
    (out / "runs" / "index.js").write_text(_js("GPXSHAPER_RUNS", list_runs(out)), encoding="utf-8")
