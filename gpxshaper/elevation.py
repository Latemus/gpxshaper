"""Elevation profile and vertical gain for routes.

Two sources:

* **Finland** – National Land Survey of Finland (Maanmittauslaitos) elevation
  model, from airborne laser scanning: bare ground (no trees or buildings),
  2 m grid, fetched here at 4 m through the open WCS service. Needs a free API
  key (see README); read from `mml-api-key` in the project's `.env` file or
  the MML_API_KEY environment variable. Licence CC BY 4.0.
* **Everywhere else, or as a fallback** – Open-Meteo elevation API (Copernicus
  DEM, ~90 m grid, a surface model that includes trees and buildings).

A route uses one source for all its points, never a mix, so the profile has no
steps where sources meet. Fetched data is cached under cache/.
"""
import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import requests

from .osm import CACHE_DIR

HEADERS = {"User-Agent": "gpxshaper/0.1"}

# --- Open-Meteo (Copernicus DEM 90 m) -----------------------------------
OM_API = "https://api.open-meteo.com/v1/elevation"
OM_BATCH = 100
_OM_CACHE_FILE = CACHE_DIR / "elevation.json"
_om_cache = None

# --- National Land Survey of Finland (laser-scanned ground model) -------
MML_WCS = "https://avoin-karttakuva.maanmittauslaitos.fi/ortokuvat-ja-korkeusmallit/wcs/v2"
MML_TILE_M = 1000        # cache tiles of 1 km x 1 km (ETRS-TM35FIN grid)
MML_SCALE = 0.5          # 2 m native -> 4 m cells (250 x 250 per tile)
MML_DIR = CACHE_DIR / "mml_dem"
MML_ATTRIBUTION = "Elevation: National Land Survey of Finland, elevation model 2 m (CC BY 4.0)"
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
# Rough bounding box of Finland; points outside never query the MML service.
FI_BBOX = (59.4, 19.0, 70.2, 31.7)  # lat min, lon min, lat max, lon max

# Per-source processing. Copernicus is noisy (tree/building heights), so it is
# smoothed harder; on six loops in Tampere it then read 20-40 % below the
# Finnish ground model. The laser-scanned ground model is accurate to well
# under a metre (checked: 4 m tile samples within 0.1 m of the 2 m cells), so
# it only needs light smoothing (~50 m) and 1 m hysteresis.
SOURCES = {
    "mml": {"label": "National Land Survey of Finland (laser-scanned ground model, 2 m)",
            "sample_m": 10, "smooth_samples": 5, "hysteresis_m": 1.0},
    "open-meteo": {"label": "Open-Meteo (Copernicus DEM 90 m)",
                   "sample_m": 40, "smooth_samples": 5, "hysteresis_m": 3.0},
}


class NoData(Exception):
    """The source has no elevation for some of the points."""


# ------------------------------------------------------------------ Open-Meteo
def _om_key(lat, lon):
    return f"{lat:.4f},{lon:.4f}"


def _om_load():
    global _om_cache
    if _om_cache is None:
        try:
            _om_cache = json.loads(_OM_CACHE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _om_cache = {}
    return _om_cache


def lookup_open_meteo(points):
    """Elevations (m) for [(lat, lon), ...]. Raises on network failure."""
    cache = _om_load()
    keys = [_om_key(la, lo) for la, lo in points]
    missing = sorted({k for k in keys if k not in cache})
    for i in range(0, len(missing), OM_BATCH):
        if i:
            time.sleep(1.0)  # stay well inside the free API's rate limits
        chunk = missing[i:i + OM_BATCH]
        lats = ",".join(k.split(",")[0] for k in chunk)
        lons = ",".join(k.split(",")[1] for k in chunk)
        for attempt in range(5):
            r = requests.get(OM_API, params={"latitude": lats, "longitude": lons}, headers=HEADERS, timeout=30)
            if r.status_code == 429 and attempt < 4:  # rate limited: back off 5, 10, 20, 40 s
                time.sleep(5 * 2 ** attempt)
                continue
            r.raise_for_status()
            break
        for k, e in zip(chunk, r.json()["elevation"]):
            cache[k] = e
    if missing:
        CACHE_DIR.mkdir(exist_ok=True)
        _OM_CACHE_FILE.write_text(json.dumps(cache), encoding="utf-8")
    return [cache[k] for k in keys]


# ------------------------------------------------- National Land Survey (MML)
def _dotenv(path):
    """Minimal .env reader: KEY=value lines, # comments, optional quotes."""
    values = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        values[k] = v.strip().strip("'\"")
    return values


def mml_api_key():
    key = os.environ.get("MML_API_KEY", "").strip()
    if not key:
        env = _dotenv(ENV_FILE)
        key = (env.get("mml-api-key") or env.get("MML_API_KEY") or "").strip()
    return key or None


_to_tm35 = None


def _tm35(lat, lon):
    """WGS84 -> ETRS-TM35FIN (EPSG:3067) easting, northing."""
    global _to_tm35
    if _to_tm35 is None:
        from pyproj import Transformer
        _to_tm35 = Transformer.from_crs(4326, 3067, always_xy=True)
    return _to_tm35.transform(np.asarray(lon), np.asarray(lat))


def _parse_ascii_grid(text):
    """ESRI ASCII grid -> (array[rows, cols] north row first, x0, y_top, cell, nodata)."""
    lines = text.splitlines()
    head, i = {}, 0
    while i < len(lines):
        parts = lines[i].split()
        if len(parts) == 2 and parts[0][0].isalpha():
            head[parts[0].lower()] = float(parts[1])
            i += 1
        else:
            break
    ncols, nrows, cell = int(head["ncols"]), int(head["nrows"]), head["cellsize"]
    x0 = head["xllcorner"] if "xllcorner" in head else head["xllcenter"] - cell / 2
    y0 = head["yllcorner"] if "yllcorner" in head else head["yllcenter"] - cell / 2
    data = np.array(" ".join(lines[i:]).split(), dtype=np.float32).reshape(nrows, ncols)
    return data, x0, y0 + nrows * cell, cell, head.get("nodata_value", -9999.0)


class _MMLTiles:
    def __init__(self, key):
        self.key = key
        self.mem = {}
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.session.auth = (key, "")  # API key as Basic-auth user, empty password

    def _path(self, tx, ty):
        return MML_DIR / f"{tx}_{ty}.npz"

    def _fetch(self, tx, ty):
        p = self._path(tx, ty)
        if p.exists():
            return
        e0, n0 = tx * MML_TILE_M, ty * MML_TILE_M
        params = {
            "service": "WCS", "version": "2.0.1", "request": "GetCoverage",
            "CoverageID": "korkeusmalli_2m", "format": "text/plain",
            "SCALEFACTOR": MML_SCALE,
        }
        url = (f"{MML_WCS}?SUBSET=E({e0},{e0 + MML_TILE_M})&SUBSET=N({n0},{n0 + MML_TILE_M})")
        for attempt in range(4):
            r = self.session.get(url, params=params, timeout=60)
            if r.status_code in (429, 502, 503, 504) and attempt < 3:
                time.sleep(2 * 2 ** attempt)
                continue
            if r.status_code in (401, 403):
                raise PermissionError("National Land Survey API key was rejected")
            if r.status_code == 404 or (r.status_code == 400 and "subset" in r.text.lower()):
                raise NoData(f"no elevation model for tile {tx},{ty}")
            r.raise_for_status()
            break
        data, x0, ytop, cell, nodata = _parse_ascii_grid(r.text)
        data[data == nodata] = np.nan
        MML_DIR.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(p, z=data, meta=np.array([x0, ytop, cell]))

    def tile(self, tx, ty):
        k = (tx, ty)
        if k not in self.mem:
            f = np.load(self._path(tx, ty))
            self.mem[k] = (f["z"], *f["meta"])
        return self.mem[k]

    def sample(self, E, N):
        E, N = np.asarray(E, float), np.asarray(N, float)
        tx, ty = np.floor(E / MML_TILE_M).astype(int), np.floor(N / MML_TILE_M).astype(int)
        tiles = sorted(set(zip(tx.tolist(), ty.tolist())))
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda t: self._fetch(*t), tiles))
        out = np.full(len(E), np.nan)
        for t in tiles:
            m = (tx == t[0]) & (ty == t[1])
            z, x0, ytop, cell = self.tile(*t)
            # bilinear interpolation between cell centres (clamped at tile edges)
            c = np.clip((E[m] - x0) / cell - 0.5, 0, z.shape[1] - 1.001)
            r = np.clip((ytop - N[m]) / cell - 0.5, 0, z.shape[0] - 1.001)
            c0, r0 = c.astype(int), r.astype(int)
            fc, fr = c - c0, r - r0
            out[m] = (z[r0, c0] * (1 - fc) * (1 - fr) + z[r0, c0 + 1] * fc * (1 - fr)
                      + z[r0 + 1, c0] * (1 - fc) * fr + z[r0 + 1, c0 + 1] * fc * fr)
        return out


_mml = None


def lookup_mml(points):
    """Elevations from the Finnish ground model. Raises NoData when a point is
    outside its coverage (or on a no-data cell), PermissionError on a bad key."""
    global _mml
    key = mml_api_key()
    if not key:
        raise NoData("no National Land Survey API key configured")
    if _mml is None or _mml.key != key:
        _mml = _MMLTiles(key)
    pts = np.asarray(points, dtype=float)
    la, lo = pts[:, 0], pts[:, 1]
    if not ((la >= FI_BBOX[0]) & (la <= FI_BBOX[2]) & (lo >= FI_BBOX[1]) & (lo <= FI_BBOX[3])).all():
        raise NoData("route is outside Finland")
    E, N = _tm35(la, lo)
    ele = _mml.sample(E, N)
    bad = np.isnan(ele)
    if bad.any():
        # a few no-data cells (e.g. edges of water areas) can be filled from
        # neighbours along the route; many mean we're outside the coverage
        if bad.mean() > 0.02:
            raise NoData("route is outside the Finnish elevation model")
        idx = np.arange(len(ele))
        ele[bad] = np.interp(idx[bad], idx[~bad], ele[~bad])
    return ele.tolist()


# ------------------------------------------------------------------ profile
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


def _profile_from(pts, dist, source, lookup):
    cfg = SOURCES[source]
    total = dist[-1]
    n = max(2, int(math.ceil(total / cfg["sample_m"])) + 1)
    sd = np.linspace(0, total, n)
    slat = np.interp(sd, dist, pts[:, 0])
    slon = np.interp(sd, dist, pts[:, 1])
    ele = np.array(lookup(list(zip(slat, slon))), dtype=float)
    k = cfg["smooth_samples"]
    if len(ele) >= k > 1:
        ele = np.convolve(np.pad(ele, k // 2, mode="edge"), np.ones(k) / k, mode="valid")
    gain, loss = _climb(ele, cfg["hysteresis_m"])
    step = max(1, len(sd) // 150)  # keep the stored profile small
    summary = {
        "gain_m": gain, "loss_m": loss,
        "min_m": float(ele.min()), "max_m": float(ele.max()),
        "profile": [[round(d / 1000, 3), round(e, 1)] for d, e in zip(sd[::step], ele[::step])],
        "source": cfg["label"],
    }
    if source == "mml":
        summary["attribution"] = MML_ATTRIBUTION
    return summary, np.interp(dist, sd, ele).tolist()


def profile(route_latlon, notes=None):
    """Elevation summary for one lap. Returns (summary dict, per-point
    elevations for the route's own points). Uses the Finnish ground model when
    the route is in Finland and an API key is set, otherwise Open-Meteo.
    Reasons for falling back are appended to `notes` (a list) if given."""
    pts = np.asarray(route_latlon, dtype=float)
    dist = _cumdist(pts)
    try:
        return _profile_from(pts, dist, "mml", lookup_mml)
    except NoData as e:
        reason = str(e)
    except Exception as e:  # network trouble, bad key, unexpected reply
        reason = f"National Land Survey lookup failed ({e})"
    if notes is not None:
        notes.append(reason)
    return _profile_from(pts, dist, "open-meteo", lookup_open_meteo)
