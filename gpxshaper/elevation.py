"""Elevation profile and vertical gain for routes.

Elevations come from the Open-Meteo elevation API (Copernicus DEM, ~90 m
grid, free, no account). Looked-up points are cached in cache/elevation.json,
keyed by coordinates rounded to ~10 m, so repeat searches in an area are free.
"""
import json
import math
import time

import numpy as np
import requests

from .osm import CACHE_DIR

API = "https://api.open-meteo.com/v1/elevation"
HEADERS = {"User-Agent": "gpxshaper/0.1"}
BATCH = 100
SAMPLE_M = 40          # distance between elevation samples along the route
SMOOTH_SAMPLES = 5     # ~200 m moving average against DEM noise
HYSTERESIS_M = 3.0     # ignore rises/falls smaller than this
# The DEM is a surface model (includes trees/buildings), so raw differences
# overstate climbing. These settings matched EU-DEM 25 m within ~10 % on a
# test loop in Tampere; treat the result as an estimate (roughly +-30 %).
_CACHE_FILE = CACHE_DIR / "elevation.json"
_cache = None


def _key(lat, lon):
    return f"{lat:.4f},{lon:.4f}"


def _load():
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _cache = {}
    return _cache


def _save():
    CACHE_DIR.mkdir(exist_ok=True)
    _CACHE_FILE.write_text(json.dumps(_cache), encoding="utf-8")


def lookup(points):
    """Elevations (m) for [(lat, lon), ...]. Raises on network failure."""
    cache = _load()
    keys = [_key(la, lo) for la, lo in points]
    missing = sorted({k for k in keys if k not in cache})
    for i in range(0, len(missing), BATCH):
        if i:
            time.sleep(1.0)  # stay well inside the free API's rate limits
        chunk = missing[i:i + BATCH]
        lats = ",".join(k.split(",")[0] for k in chunk)
        lons = ",".join(k.split(",")[1] for k in chunk)
        for attempt in range(5):
            r = requests.get(API, params={"latitude": lats, "longitude": lons}, headers=HEADERS, timeout=30)
            if r.status_code == 429 and attempt < 4:  # rate limited: back off 5, 10, 20, 40 s
                time.sleep(5 * 2 ** attempt)
                continue
            r.raise_for_status()
            break
        for k, e in zip(chunk, r.json()["elevation"]):
            cache[k] = e
    if missing:
        _save()
    return [cache[k] for k in keys]


def _cumdist(latlon):
    a = np.radians(np.asarray(latlon, dtype=float))
    dlat = np.diff(a[:, 0])
    dlon = np.diff(a[:, 1]) * np.cos((a[1:, 0] + a[:-1, 0]) / 2)
    return np.concatenate([[0.0], np.cumsum(6_371_000 * np.hypot(dlat, dlon))])


def _climb(ele, hysteresis):
    """Total ascent and descent, ignoring wiggles smaller than `hysteresis`."""
    gain = loss = 0.0
    ref = ele[0]
    for v in ele[1:]:
        if v > ref + hysteresis:
            gain += v - ref
            ref = v
        elif v < ref - hysteresis:
            loss += ref - v
            ref = v
    return float(gain), float(loss)


def profile(route_latlon):
    """Elevation summary for one lap. Returns
    (summary dict, per-point elevations for the route's own points)."""
    pts = np.asarray(route_latlon, dtype=float)
    dist = _cumdist(pts)
    total = dist[-1]
    n = max(2, int(math.ceil(total / SAMPLE_M)) + 1)
    sd = np.linspace(0, total, n)
    slat = np.interp(sd, dist, pts[:, 0])
    slon = np.interp(sd, dist, pts[:, 1])
    ele = np.array(lookup(list(zip(slat, slon))), dtype=float)
    if len(ele) >= SMOOTH_SAMPLES:
        k = np.ones(SMOOTH_SAMPLES) / SMOOTH_SAMPLES
        ele = np.convolve(np.pad(ele, SMOOTH_SAMPLES // 2, mode="edge"), k, mode="valid")
    gain, loss = _climb(ele, HYSTERESIS_M)
    step = max(1, len(sd) // 150)  # keep the stored profile small
    summary = {
        "gain_m": gain, "loss_m": loss,
        "min_m": float(ele.min()), "max_m": float(ele.max()),
        "profile": [[round(d / 1000, 3), round(e, 1)] for d, e in zip(sd[::step], ele[::step])],
        "source": "Open-Meteo (Copernicus DEM 90 m)",
    }
    return summary, np.interp(dist, sd, ele).tolist()
