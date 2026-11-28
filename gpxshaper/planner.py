"""Route planner: turn a hand-drawn sketch into a route on real paths.

The sketch is a smooth line (the page draws a spline through the clicked
points and sends it densified). The route follows it as closely as the path
network allows. With optional min/max lengths the sketch is stretched or
shrunk around its start point until the routed length lands in that range.
"""
import math
import threading
import time

import numpy as np

from . import elevation
from .fit import LineRouter, ShapeFitter, _route_cum
from .osm import load_graph

PAVED = {"asphalt", "paved", "concrete", "concrete:plates", "concrete:lanes", "paving_stones", "sett",
         "cobblestone", "unhewn_cobblestone", "chipseal", "metal", "wood", "bricks"}
UNPAVED = {"unpaved", "gravel", "fine_gravel", "compacted", "dirt", "earth", "ground", "grass", "sand",
           "pebblestone", "woodchips", "mud", "rock", "grass_paver", "stepping_stones"}
# road types for the comparison; anything else counts as "path"
STREETS = {"residential", "living_street", "service", "unclassified"}
ROADS = {"tertiary", "tertiary_link", "secondary", "secondary_link", "primary", "primary_link", "road"}
# when OSM has no surface tag, a reasonable guess from the way type
GUESS_PAVED = STREETS | ROADS | {"cycleway", "pedestrian"}
GUESS_UNPAVED = {"track", "path", "bridleway"}

MAX_STRETCH = 1.6  # a length limit may grow the sketch by at most this much

DEFAULTS = {"profile": "run", "closed": True, "min_km": None, "max_km": None,
            "signal_penalty": 400.0, "corridor": 30.0, "smooth": 1.0}


class Superseded(Exception):
    """A newer request for the same route arrived while this one waited."""


class _Area:
    def __init__(self, lat, lon, radius, profile):
        self.lat, self.lon, self.radius, self.profile = lat, lon, radius, profile
        self.G, self.proj, self.signals = load_graph(lat, lon, radius, profile)
        self.router = LineRouter(ShapeFitter(self.G, np.zeros((3, 2)), 1.0))

    def covers(self, lat, lon, r, profile):
        if profile != self.profile:
            return False
        dy = (lat - self.lat) * 110_540
        dx = (lon - self.lon) * 111_320 * math.cos(math.radians(self.lat))
        return math.hypot(dx, dy) + r <= self.radius


class Planner:
    """Keeps loaded map areas in memory; one plan is computed at a time."""

    def __init__(self, keep: int = 2):
        self.areas, self.keep = [], keep
        self.lock = threading.Lock()
        self.seq_lock = threading.Lock()
        self.latest = {}

    def _area(self, lat, lon, need_r, profile):
        for a in self.areas:
            if a.covers(lat, lon, need_r, profile):
                self.areas.remove(a)
                self.areas.insert(0, a)
                return a
        # snap the centre to a ~2 km grid and round the radius up to whole km,
        # so small edits reuse both this area and the cached OSM download
        glat = round(lat / 0.02) * 0.02
        glon = round(lon / 0.04) * 0.04
        off = math.hypot((lat - glat) * 110_540, (lon - glon) * 111_320 * math.cos(math.radians(lat)))
        radius = int(math.ceil((need_r + off) / 1000) * 1000)
        a = _Area(glat, glon, radius, profile)
        self.areas = [a] + self.areas[: self.keep - 1]
        return a

    def plan(self, params: dict) -> dict:
        # The page re-plans on every edit. Requests queue behind the lock (a
        # map download can take minutes), so skip any that a newer edit of
        # the same route has made pointless.
        key, seq = params.get("key"), params.get("seq")
        if key is not None:
            with self.seq_lock:
                self.latest[key] = max(seq or 0, self.latest.get(key, 0))
        with self.lock:
            if key is not None and seq is not None and self.latest.get(key, 0) > seq:
                raise Superseded()
            return self._plan(params)

    def _plan(self, params: dict) -> dict:
        t0 = time.time()
        p = {**DEFAULTS, **{k: v for k, v in params.items() if v is not None and v != ""}}
        sketch = np.asarray(p["sketch"], dtype=float)
        if sketch.ndim != 2 or sketch.shape[0] < 2 or sketch.shape[1] != 2:
            raise ValueError("sketch needs at least two [lat, lon] points")
        if p["profile"] not in ("run", "bike"):
            raise ValueError("profile must be run or bike")
        closed = bool(p["closed"])
        lo = float(p["min_km"]) * 1000 if p["min_km"] is not None else None
        hi = float(p["max_km"]) * 1000 if p["max_km"] is not None else None
        if lo is not None and hi is not None and lo > hi:
            raise ValueError("minimum length is larger than the maximum")

        # map area: around the sketch, with room to stretch it
        lat_c, lon_c = sketch[:, 0].mean(), sketch[:, 1].mean()
        ky, kx = 110_540, 111_320 * math.cos(math.radians(lat_c))
        dxy = np.column_stack([(sketch[:, 1] - lon_c) * kx, (sketch[:, 0] - lat_c) * ky])
        reach = float(np.linalg.norm(dxy, axis=1).max())
        if reach > 40_000:
            raise ValueError("sketch is too large (over 40 km from its centre)")
        # use a loaded map area if it covers the sketch; otherwise download one
        # with headroom, so stretching for length limits rarely needs another
        area = next((a for a in self.areas if a.covers(lat_c, lon_c, reach + 600, p["profile"])), None)
        if area is None:
            area = self._area(lat_c, lon_c, 1.4 * reach + 2000, p["profile"])
        opts = dict(corridor=float(p["corridor"]), smooth=float(p["smooth"]),
                    signal_penalty=float(p["signal_penalty"]))
        note = None
        nodes, scale, length, capped = self._fit(area, sketch, reach, closed, lo, hi, opts)
        if capped:
            # needed more stretch than the loaded area allows: load a bigger one
            try:
                bigger = self._area(lat_c, lon_c, reach + 2 * reach * (MAX_STRETCH - 1) + 1300, p["profile"])
            except Exception as e:  # keep the best route we have
                note = f"Could not load more map data to stretch further ({e})"
            else:
                if self._max_stretch(bigger, sketch) > scale + 1e-3:
                    area = bigger
                    nodes, scale, length, capped = self._fit(area, sketch, reach, closed, lo, hi, opts)
        x, y = area.proj.to_xy(sketch[:, 0], sketch[:, 1])
        base = np.column_stack([x, y])
        origin = base[0].copy()
        result = self._describe(area, nodes, base, origin, scale, closed, lo, hi, p, t0)
        result["note"] = note
        return result

    @staticmethod
    def _max_stretch(area, sketch):
        """Largest scale (up to MAX_STRETCH) at which the sketch, grown around
        its start, still stays inside the loaded map area (with a margin)."""
        x, y = area.proj.to_xy(sketch[:, 0], sketch[:, 1])
        base = np.column_stack([x, y])  # area projection: its centre is (0, 0)
        o, limit = base[0], area.radius - 800

        def fits(s):
            return np.linalg.norm(o + (base - o) * s, axis=1).max() <= limit
        if fits(MAX_STRETCH):
            return MAX_STRETCH
        lo_s, hi_s = 1.0, MAX_STRETCH
        for _ in range(20):
            mid = (lo_s + hi_s) / 2
            lo_s, hi_s = (mid, hi_s) if fits(mid) else (lo_s, mid)
        return lo_s

    def _fit(self, area, sketch, reach, closed, lo, hi, opts):
        """Route the sketch, rescaling it around its start until the length
        is within [lo, hi]. Returns (nodes, scale, length, capped) where capped
        means a bigger map area would allow more stretching."""
        G, router = area.G, area.router
        x, y = area.proj.to_xy(sketch[:, 0], sketch[:, 1])
        base = np.column_stack([x, y])
        origin = base[0].copy()  # scaling keeps the start where it was drawn
        stretch = self._max_stretch(area, sketch)

        def run(scale):
            nodes = router.route(origin + (base - origin) * scale, closed, **opts)
            return nodes, _route_cum(G, nodes)[-1]

        def ok(length):
            return (lo is None or length >= lo) and (hi is None or length <= hi)

        scale, tries = 1.0, []
        nodes, length = run(scale)
        tries.append((scale, length))
        target = None
        if lo is not None and length < lo:
            target = lo + 0.25 * (hi - lo) if hi is not None else lo * 1.01
        elif hi is not None and length > hi:
            target = hi - 0.25 * (hi - lo) if lo is not None else hi * 0.99
        if target is None:
            return nodes, scale, length, False

        def rank(length):  # in range first, then closest to the aim
            return (not ok(length), abs(length - target))
        best = (rank(length), scale, nodes, length)
        for _ in range(12):
            s_new = scale * target / max(length, 1.0)
            short = [t for t in tries if t[1] < target]
            long_ = [t for t in tries if t[1] > target]
            if short and long_:
                # bracketed: bisect. Length can jump (a stretched sketch may
                # cross a lake or motorway and force a detour), which throws
                # off secant steps.
                s_lo = max(short, key=lambda t: t[1])[0]
                s_hi = min(long_, key=lambda t: t[1])[0]
                if abs(s_hi - s_lo) < 0.004:
                    break
                s_new = (s_lo + s_hi) / 2
            elif len(tries) >= 2:
                (s0, l0), (s1, l1) = tries[-2], tries[-1]
                if abs(l1 - l0) > 1 and abs(s1 - s0) > 1e-4:
                    sec = s1 + (target - l1) * (s1 - s0) / (l1 - l0)
                    if 0.7 * s_new < sec < 1.3 * s_new:
                        s_new = sec
            if s_new >= stretch and scale >= stretch - 1e-6:
                break  # already at the limit
            scale = float(np.clip(s_new, 0.3, stretch))
            nodes, length = run(scale)
            tries.append((scale, length))
            if rank(length) < best[0]:
                best = (rank(length), scale, nodes, length)
            if ok(length):
                break
        _, scale, nodes, length = best
        capped = not ok(length) and lo is not None and length < lo and stretch < MAX_STRETCH - 1e-6
        return nodes, scale, length, capped

    def _describe(self, area, nodes, base, origin, scale, closed, lo, hi, p, t0):
        G, proj = area.G, area.proj
        latlon = [[G.nodes[n]["lat"], G.nodes[n]["lon"]] for n in nodes]
        cum = _route_cum(G, nodes)
        length = cum[-1]

        # reuse within this route: edges driven more than once
        counts = {}
        for u, v in zip(nodes, nodes[1:]):
            k = (u, v) if u < v else (v, u)
            counts[k] = counts.get(k, 0) + 1
        repeat_segs, cur, reused = [], [], 0.0
        for i, (u, v) in enumerate(zip(nodes, nodes[1:])):
            k = (u, v) if u < v else (v, u)
            if counts[k] > 1:
                reused += G[u][v]["length"]
                if not cur:
                    cur = [latlon[i]]
                cur.append(latlon[i + 1])
            elif cur:
                repeat_segs.append(cur)
                cur = []
        if cur:
            repeat_segs.append(cur)

        # surface and road type shares (metres)
        surface = {"paved": 0.0, "unpaved": 0.0, "unknown": 0.0}
        guessed = 0.0
        kind = {"path": 0.0, "street": 0.0, "road": 0.0}
        for u, v in zip(nodes, nodes[1:]):
            d = G[u][v]
            L, hw, sf = d["length"], d.get("hw"), d.get("surface")
            if sf in PAVED:
                surface["paved"] += L
            elif sf in UNPAVED:
                surface["unpaved"] += L
            elif hw in GUESS_PAVED:
                surface["paved"] += L
                guessed += L
            elif hw in GUESS_UNPAVED:
                surface["unpaved"] += L
                guessed += L
            else:
                surface["unknown"] += L
            kind["road" if hw in ROADS else "street" if hw in STREETS else "path"] += L

        flags = [G.nodes[n]["signal"] for n in nodes]
        signal_pts = [latlon[i] for i in range(1, len(nodes)) if flags[i] and not flags[i - 1]]

        # how closely the route follows the (possibly scaled) sketch
        from scipy.spatial import cKDTree
        from .fit import _densify
        sk = origin + (base - origin) * scale
        dense_sk = _densify(sk, 10, closed=closed)
        xy = np.array([(G.nodes[n]["x"], G.nodes[n]["y"]) for n in nodes])
        dense_rt = _densify(xy, 10, closed=False)
        d1, _ = cKDTree(dense_sk).query(dense_rt)
        d2, _ = cKDTree(dense_rt).query(dense_sk)
        slat, slon = proj.to_latlon(sk[:, 0], sk[:, 1])

        ele_info, ele_pts, ele_note = None, None, None
        try:
            notes = []
            ele_info, ele_pts = elevation.profile(latlon, notes)
            ele_note = notes[0] if notes else None
        except Exception as e:  # keep the route without elevation
            ele_note = f"Elevation unavailable ({e})"

        in_range = (lo is None or length >= lo) and (hi is None or length <= hi)
        return {
            "length_km": length / 1000,
            "route": latlon,
            "ele": [round(e, 1) for e in ele_pts] if ele_pts else None,
            "nodes": [int(n) for n in nodes],
            "closed": closed,
            "scale": scale,
            "sketch_used": [[float(a), float(b)] for a, b in zip(slat, slon)] if abs(scale - 1) > 1e-6 else None,
            "in_range": in_range,
            "min_km": lo / 1000 if lo is not None else None,
            "max_km": hi / 1000 if hi is not None else None,
            "deviation_m": float(0.5 * (d1.mean() + d2.mean())),
            "max_deviation_m": float(max(d1.max(), d2.max())),
            "reused_km": reused / 1000,
            "reused_frac": reused / length if length else 0.0,
            "repeat_segments": repeat_segs,
            "signals": len(signal_pts),
            "signal_pts": signal_pts,
            "surface_km": {k: v / 1000 for k, v in surface.items()},
            "surface_guessed_km": guessed / 1000,
            "kind_km": {k: v / 1000 for k, v in kind.items()},
            "elevation": ele_info,
            "gain_m": ele_info["gain_m"] if ele_info else None,
            "elevation_note": ele_note,
            "profile": p["profile"],
            "duration_s": round(time.time() - t0, 1),
        }
