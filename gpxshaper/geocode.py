"""Turn an address or postal code into coordinates using OpenStreetMap Nominatim
(free, no account). Results are cached in cache/geocode.json."""
import json
from pathlib import Path

import requests

from .osm import CACHE_DIR

NOMINATIM = "https://nominatim.openstreetmap.org/search"
HEADERS = {"User-Agent": "gpxshaper/0.1"}
_CACHE = CACHE_DIR / "geocode.json"


def _load_cache() -> dict:
    if _CACHE.exists():
        return json.loads(_CACHE.read_text(encoding="utf-8"))
    return {}


def geocode(address: str = None, postcode: str = None, country: str = "fi"):
    """Return (lat, lon, display_name)."""
    if postcode:
        params = {"postalcode": postcode, "countrycodes": country}
    else:
        params = {"q": address, "countrycodes": country}
    params.update({"format": "jsonv2", "limit": 1})
    key = json.dumps(params, sort_keys=True)

    cache = _load_cache()
    if key in cache:
        return tuple(cache[key])

    r = requests.get(NOMINATIM, params=params, headers=HEADERS, timeout=30)
    r.raise_for_status()
    hits = r.json()
    if not hits:
        raise SystemExit(f"Could not find location for {postcode or address!r}")
    hit = hits[0]
    result = (float(hit["lat"]), float(hit["lon"]), hit.get("display_name", ""))
    CACHE_DIR.mkdir(exist_ok=True)
    cache[key] = result
    _CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    return result
