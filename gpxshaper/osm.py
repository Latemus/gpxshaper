"""Fetch the OpenStreetMap path network via Overpass and build a routable graph."""
import hashlib
import json
import math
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


def _overpass(query: str) -> dict:
    key = hashlib.sha1(query.encode()).hexdigest()[:16]
    CACHE_DIR.mkdir(exist_ok=True)
    cache_file = CACHE_DIR / f"overpass_{key}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text(encoding="utf-8"))

    last_err = None
    for url in OVERPASS_URLS:
        try:
            print(f"  fetching OSM data from {url} ...")
            r = requests.post(url, data={"data": query}, timeout=240,
                              headers={"User-Agent": "gpxshaper/0.1"})
            r.raise_for_status()
            data = r.json()
            cache_file.write_text(json.dumps(data), encoding="utf-8")
            return data
        except Exception as e:  # try next mirror
            last_err = e
            print(f"  failed: {e}")
    raise SystemExit(f"Could not fetch OSM data: {last_err}")


def _fetch(lat: float, lon: float, radius_m: int, profile: str) -> dict:
    highways = "|".join(PROFILES[profile])
    return _overpass(
        f'[out:json][timeout:180][bbox:{_bbox(lat, lon, radius_m)}];'
        f'way[highway~"^({highways})$"];'
        f'out body qt;>;out skel qt;'
    )


def _fetch_signals(lat: float, lon: float, radius_m: int) -> list:
    """Traffic-light nodes: junction signals and signalled crossings."""
    data = _overpass(
        f'[out:json][timeout:120][bbox:{_bbox(lat, lon, radius_m)}];'
        f'(node[highway=traffic_signals];node[crossing=traffic_signals];'
        f'node["crossing:signals"=yes];);out skel qt;'
    )
    return [(el["lat"], el["lon"]) for el in data["elements"] if el["type"] == "node"]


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
    data = _fetch(lat, lon, radius_m, profile)
    proj = Projection(lat, lon)
    nodes = {}
    for el in data["elements"]:
        if el["type"] == "node":
            nodes[el["id"]] = (el["lat"], el["lon"])

    avoid_xy = [(*map(float, proj.to_xy(a_lat, a_lon)), r) for a_lat, a_lon, r in avoid]

    def avoided(x, y):
        return any((x - ax) ** 2 + (y - ay) ** 2 < r * r for ax, ay, r in avoid_xy)

    weights = PROFILES[profile]
    G = nx.Graph()
    for el in data["elements"]:
        if el["type"] != "way":
            continue
        tags = el.get("tags", {})
        if not _allowed(tags, profile):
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

    signals = _fetch_signals(lat, lon, radius_m)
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
