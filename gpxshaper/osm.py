"""Fetch the OpenStreetMap path network via Overpass and build a routable graph."""
import hashlib
import json
import math
import time
from pathlib import Path

import networkx as nx
import numpy as np
import requests

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
CACHE_DIR = Path(__file__).resolve().parent.parent / "cache"

# highway value -> cost multiplier (lower = preferred)
PROFILES = {
    "run": {
        "footway": 1.0, "path": 1.0, "pedestrian": 1.0, "track": 1.0,
        "cycleway": 1.0, "bridleway": 1.0, "living_street": 1.0,
        "residential": 1.1, "service": 1.2, "unclassified": 1.2,
        "steps": 1.4, "road": 1.3,
        "tertiary": 1.4, "tertiary_link": 1.4,
        "secondary": 1.8, "secondary_link": 1.8,
    },
    "bike": {
        "cycleway": 1.0, "residential": 1.0, "living_street": 1.0,
        "unclassified": 1.0, "tertiary": 1.1, "tertiary_link": 1.1,
        "track": 1.2, "path": 1.3, "service": 1.3,
        # Finnish shared foot/cycle paths are often tagged footway
        "footway": 1.4, "pedestrian": 1.5, "road": 1.3,
        "secondary": 1.4, "secondary_link": 1.4,
        "primary": 2.0, "primary_link": 2.0,
    },
}


class Projection:
    """Local equirectangular projection in metres around a centre point."""

    def __init__(self, lat0: float, lon0: float):
        self.lat0, self.lon0 = lat0, lon0
        self.kx = 111_320.0 * math.cos(math.radians(lat0))
        self.ky = 110_540.0

    def to_xy(self, lat, lon):
        return (np.asarray(lon) - self.lon0) * self.kx, (np.asarray(lat) - self.lat0) * self.ky

    def to_latlon(self, x, y):
        return np.asarray(y) / self.ky + self.lat0, np.asarray(x) / self.kx + self.lon0


def _bbox(lat: float, lon: float, radius_m: int) -> str:
    dlat = radius_m / 110_540.0
    dlon = radius_m / (111_320.0 * math.cos(math.radians(lat)))
    return f"{lat - dlat:.5f},{lon - dlon:.5f},{lat + dlat:.5f},{lon + dlon:.5f}"


class OSMDownloadError(RuntimeError):
    """Map data could not be downloaded from any Overpass server."""


def _overpass_cached(query: str):
    f = CACHE_DIR / f"overpass_{hashlib.sha1(query.encode()).hexdigest()[:16]}.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def _post(query: str, timeout=(10, 120)) -> dict:
    last_err = None
    for url in OVERPASS_URLS:
        try:
            print(f"  fetching OSM data from {url} ...", flush=True)
            r = requests.post(url, data={"data": query}, timeout=timeout,
                              headers={"User-Agent": "gpxshaper/0.1"})
            r.raise_for_status()
            return r.json()
        except Exception as e:  # try next mirror
            last_err = e
            print(f"  failed: {e}", flush=True)
    raise OSMDownloadError(f"OpenStreetMap servers are not responding ({last_err})")


# --- map data in fixed tiles -------------------------------------------
# Small requests succeed far more often on busy Overpass servers than one big
# one, and a tile downloaded once is reused by every later search or plan.
TILE_LAT, TILE_LON = 0.04, 0.08          # ~4.4 km x 4.2 km at 61.5 N
TILE_DIR = CACHE_DIR / "tiles"
ALL_HIGHWAYS = sorted({h for prof in PROFILES.values() for h in prof})
RETRY_AFTER_S = 90                       # don't hammer servers that just failed
_tile_failed = {}


def _tile_query(i: int, j: int) -> str:
    s, w = i * TILE_LAT, j * TILE_LON
    bbox = f"{s:.5f},{w:.5f},{s + TILE_LAT:.5f},{w + TILE_LON:.5f}"
    return (f'[out:json][timeout:90][bbox:{bbox}];'
            f'(way[highway~"^({"|".join(ALL_HIGHWAYS)})$"];'
            f'node[highway=traffic_signals];node[crossing=traffic_signals];node["crossing:signals"=yes];);'
            f'out body qt;>;out skel qt;')


def _tile(i: int, j: int) -> dict:
    f = TILE_DIR / f"t1_{i}_{j}.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    failed = _tile_failed.get((i, j))
    if failed and time.time() - failed[0] < RETRY_AFTER_S:
        raise OSMDownloadError(f"{failed[1]} - try again in a minute")
    try:
        data = _post(_tile_query(i, j))
    except OSMDownloadError as e:
        _tile_failed[(i, j)] = (time.time(), str(e))
        raise
    TILE_DIR.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data), encoding="utf-8")
    return data


def _tiles_for(lat: float, lon: float, radius_m: float):
    dlat = radius_m / 110_540.0
    dlon = radius_m / (111_320.0 * math.cos(math.radians(lat)))
    return [(i, j)
            for i in range(math.floor((lat - dlat) / TILE_LAT), math.floor((lat + dlat) / TILE_LAT) + 1)
            for j in range(math.floor((lon - dlon) / TILE_LON), math.floor((lon + dlon) / TILE_LON) + 1)]


def _fetch_area(lat: float, lon: float, radius_m: int, profile: str):
    """(elements, signal lat/lons) for the area. Uses an older single-query
    download from the cache when one exists, otherwise tiles."""
    highways = "|".join(PROFILES[profile])
    old_paths = _overpass_cached(f'[out:json][timeout:180][bbox:{_bbox(lat, lon, radius_m)}];'
                                 f'way[highway~"^({highways})$"];out body qt;>;out skel qt;')
    old_sig = _overpass_cached(f'[out:json][timeout:120][bbox:{_bbox(lat, lon, radius_m)}];'
                               f'(node[highway=traffic_signals];node[crossing=traffic_signals];'
                               f'node["crossing:signals"=yes];);out skel qt;')
    if old_paths is not None and old_sig is not None:
        return old_paths["elements"], [(e["lat"], e["lon"]) for e in old_sig["elements"] if e["type"] == "node"]

    tiles = _tiles_for(lat, lon, radius_m)
    todo = [t for t in tiles if not (TILE_DIR / f"t1_{t[0]}_{t[1]}.json").exists()]
    if todo:
        print(f"  downloading {len(todo)} of {len(tiles)} map tiles", flush=True)
    ways, nodes, signals = {}, {}, {}
    for n, (i, j) in enumerate(tiles, 1):
        if (i, j) in todo:
            print(f"  tile {todo.index((i, j)) + 1}/{len(todo)}", flush=True)
        for el in _tile(i, j)["elements"]:
            if el["type"] == "way":
                ways[el["id"]] = el
            elif el["type"] == "node":
                nodes[el["id"]] = el
                t = el.get("tags")
                if t and (t.get("highway") == "traffic_signals" or t.get("crossing") == "traffic_signals"
                          or t.get("crossing:signals") == "yes"):
                    signals[el["id"]] = (el["lat"], el["lon"])
    return list(ways.values()) + list(nodes.values()), list(signals.values())


def _allowed(tags: dict, profile: str) -> bool:
    access = tags.get("access")
    if profile == "run":
        mode = tags.get("foot")
    else:
        mode = tags.get("bicycle")
        if tags.get("highway") == "steps":
            return False
    if mode in ("no",):
        return False
    if access in ("private", "no") and mode not in ("yes", "designated", "permissive"):
        return False
    if tags.get("service") in ("driveway", "parking_aisle"):
        return False
    if tags.get("area") == "yes":
        return False
    return True


def load_graph(lat: float, lon: float, radius_m: int, profile: str,
               avoid: list = (), signal_radius_m: float = 25.0):
    """Return (graph, projection, signals_latlon).

    Graph nodes carry x/y in metres and 'signal' (within signal_radius_m of a
    traffic light); edges carry length (m), cost multiplier, OSM highway type
    'hw' and surface tag, and an integer id 'eid'. `avoid` is a list of (lat, lon, radius_m) circles whose nodes are
    removed from the network."""
    elements, signals = _fetch_area(lat, lon, radius_m, profile)
    proj = Projection(lat, lon)
    nodes = {}
    for el in elements:
        if el["type"] == "node":
            nodes[el["id"]] = (el["lat"], el["lon"])

    avoid_xy = [(*map(float, proj.to_xy(a_lat, a_lon)), r) for a_lat, a_lon, r in avoid]

    def avoided(x, y):
        return any((x - ax) ** 2 + (y - ay) ** 2 < r * r for ax, ay, r in avoid_xy)

    weights = PROFILES[profile]
    G = nx.Graph()
    for el in elements:
        if el["type"] != "way":
            continue
        tags = el.get("tags", {})
        if tags.get("highway") not in weights or not _allowed(tags, profile):
            continue
        mult = weights.get(tags.get("highway"), 1.5)
        nds = [n for n in el["nodes"] if n in nodes]
        for a, b in zip(nds, nds[1:]):
            if a == b:
                continue
            for n in (a, b):
                if n not in G:
                    x, y = proj.to_xy(*nodes[n])
                    G.add_node(n, x=float(x), y=float(y), lat=nodes[n][0], lon=nodes[n][1])
            ax, ay = G.nodes[a]["x"], G.nodes[a]["y"]
            bx, by = G.nodes[b]["x"], G.nodes[b]["y"]
            length = math.hypot(bx - ax, by - ay)
            if G.has_edge(a, b) and G[a][b]["length"] * G[a][b]["mult"] <= length * mult:
                continue
            G.add_edge(a, b, length=length, mult=mult, hw=tags.get("highway"), surface=tags.get("surface"))

    if avoid_xy:
        G.remove_nodes_from([n for n, d in G.nodes(data=True) if avoided(d["x"], d["y"])])

    # keep the largest connected component
    largest = max(nx.connected_components(G), key=len)
    G = G.subgraph(largest).copy()
    for i, (u, v, d) in enumerate(G.edges(data=True)):
        d["eid"] = i

    ids = list(G.nodes)
    xy = np.array([(G.nodes[n]["x"], G.nodes[n]["y"]) for n in ids])
    flags = np.zeros(len(ids), dtype=bool)
    if signals:
        sx, sy = proj.to_xy(*np.array(signals).T)
        from scipy.spatial import cKDTree
        d, _ = cKDTree(np.column_stack([sx, sy])).query(xy, distance_upper_bound=signal_radius_m)
        flags = np.isfinite(d)
    for n, f in zip(ids, flags):
        G.nodes[n]["signal"] = bool(f)
    return G, proj, signals
