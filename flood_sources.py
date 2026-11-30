"""Pick one flood-depth source per point: the most detailed one that has a depth there.

Order (most to least detailed):
  1. TWDB 2025 combined-peril rasters (installed Texas tiles, 3 m, 4 floods)
  2. FEMA Base Level Engineering depths (USGS-hosted service, mostly TX/OK, 2 floods)
  3. JRC global river flood maps (installed tiles, ~90 m, 7 floods, rivers only)

A point's curve always comes from ONE source. The sources come from different
models and disagree (a 50-point San Antonio test found 1% depths about 1 ft apart
and typed-depth odds often 10x apart), so mixing them would give a slope that
reflects the disagreement rather than the flood. Each result names its source.
"""
from __future__ import annotations

from functools import lru_cache
import math
from pathlib import Path
from urllib.parse import urlencode

from hazard_providers import fetch_json

ROOT = Path(__file__).resolve().parent
JRC_DIR = ROOT / "data" / "jrc"
JRC_RETURN_PERIODS = (10, 20, 50, 75, 100, 200, 500)
JRC_SOURCE_URL = "https://jeodpp.jrc.ec.europa.eu/ftp/jrc-opendata/CEMS-GLOFAS/flood_hazard/"
FEMA_SERVICE = "https://txgeo.usgs.gov/arcgis/rest/services/FEMA_EBFE/EBFE/MapServer"
FEMA_SOURCE_URL = "https://webapps.usgs.gov/infrm/estbfe/"
# Raster layers of the service: 1% and 0.2% annual-chance depth in feet.
FEMA_LAYERS = {"1": 12, "0.2": 16}
# The service resamples to the map scale it is asked for. Ask for a ~100 m window at
# 100 px so each pixel is about 1 m, finer than the 10 ft (3 m) source cells; a wide
# window returns smoothed values (1.68 ft instead of 2.69 ft at one test point).
FEMA_WINDOW_DEG = 0.0005
FT = 0.3048
PERMANENT_WATER_FILL_M = 1.0

SOURCES = {
    "twdb": {"name": "TWDB 2025 flood-depth model", "short": "TWDB",
             "coverage": "Installed Texas tiles; rain and river flooding combined; 3 m cells",
             "model": "2025 existing conditions, scenario 5 (combined peril)"},
    "fema": {"name": "FEMA Base Level Engineering estimated depths", "short": "FEMA BLE",
             "coverage": "FEMA BLE study areas (mostly Texas and Oklahoma); river flooding; 10 ft cells",
             "model": "Base Level Engineering 1% and 0.2% annual-chance depth grids"},
    "jrc": {"name": "JRC global river flood hazard maps v2.1", "short": "JRC",
            "coverage": "Installed JRC tiles; larger rivers only (no heavy-rain or coastal flooding); ~90 m cells",
            "model": "Copernicus GloFAS river flood hazard maps (LISFLOOD-FP)"},
}


def _depth_ft_status(depth_ft):
    return "sampled" if depth_ft is not None else "no_mapped_depth"


def twdb_depths(lat: float, lon: float) -> dict | None:
    """TWDB event depths, or None when no TWDB tile is installed for this point."""
    from server import SOURCE_URL, lookup
    sample = lookup(lat, lon)
    events = sample["events"]
    if all(entry["status"] == "not_installed" for entry in events.values()):
        return None
    return {"source": "twdb", "source_url": SOURCE_URL, "tile": sample["tile"],
            "events": [{"frequency_pct": float(chance), "depth_ft": entry["depth_ft"], "status": entry["status"]}
                       for chance, entry in events.items()]}


@lru_cache(maxsize=512)
def _fema_identify(lat: float, lon: float) -> tuple:
    """(depth_1pct_ft, depth_0.2pct_ft); raises on network or service errors (not cached)."""
    e = FEMA_WINDOW_DEG
    query = urlencode({"geometry": f"{lon},{lat}", "geometryType": "esriGeometryPoint", "sr": 4326,
                       "layers": "all:" + ",".join(str(v) for v in FEMA_LAYERS.values()), "tolerance": 0,
                       "mapExtent": f"{lon - e},{lat - e},{lon + e},{lat + e}", "imageDisplay": "100,100,96",
                       "returnGeometry": "false", "f": "json"})
    payload, _ = fetch_json(f"{FEMA_SERVICE}/identify?{query}")
    if "error" in payload:
        raise ValueError(f"FEMA service error: {payload['error'].get('message', 'unknown')}")
    values = {}
    for result in payload.get("results", []):
        try:
            depth = float(result["attributes"]["Service Pixel Value"])
        except (KeyError, TypeError, ValueError):
            continue  # "NoData": outside the mapped flood extent or the study area
        if math.isfinite(depth) and depth > 0:
            values[result.get("layerId")] = depth
    return tuple(values.get(FEMA_LAYERS[k]) for k in ("1", "0.2"))


def fema_depths(lat: float, lon: float) -> dict:
    depth_1, depth_02 = _fema_identify(round(lat, 6), round(lon, 6))
    return {"source": "fema", "source_url": FEMA_SOURCE_URL, "tile": None,
            "events": [{"frequency_pct": 1.0, "depth_ft": depth_1, "status": _depth_ft_status(depth_1)},
                       {"frequency_pct": 0.2, "depth_ft": depth_02, "status": _depth_ft_status(depth_02)}]}


def jrc_tile(lat: float, lon: float) -> str:
    """JRC tiles are 10 degrees, named by their north-west corner, e.g. N30_W100."""
    north = math.floor(lat / 10) * 10 + 10
    west = math.floor(lon / 10) * 10
    ns = f"N{north:02d}" if north >= 0 else f"S{-north:02d}"
    ew = f"W{-west:03d}" if west < 0 else f"E{west:03d}"
    return f"{ns}_{ew}"


def _jrc_file(rp: int, tile: str) -> Path | None:
    matches = sorted((JRC_DIR / f"RP{rp}").glob(f"ID*_{tile}_RP{rp}_depth.tif"))
    return matches[0] if matches else None


def _sample(path: Path, lat: float, lon: float) -> float | None:
    import rasterio
    with rasterio.open(path) as raster:
        if not (raster.bounds.left <= lon < raster.bounds.right and raster.bounds.bottom <= lat < raster.bounds.top):
            return None
        value = next(raster.sample([(lon, lat)], masked=True))[0]
        if getattr(value, "mask", False):
            return None
        value = float(value)
        return value if math.isfinite(value) and value > 0 else None


def jrc_depths(lat: float, lon: float) -> dict | None:
    """JRC depths for the 7 return periods, or None when the tile is not installed."""
    tile = jrc_tile(lat, lon)
    events, installed = [], False
    for rp in JRC_RETURN_PERIODS:
        path = _jrc_file(rp, tile)
        entry = {"frequency_pct": 100 / rp, "depth_ft": None, "status": "not_installed"}
        if path:
            installed = True
            try:
                depth_m = _sample(path, lat, lon)
                entry.update(depth_ft=None if depth_m is None else depth_m / FT, status=_depth_ft_status(depth_m))
            except Exception as exc:  # one damaged tile must not hide the others
                print(f"Could not read {path}: {exc}")
                entry["status"] = "read_error"
        events.append(entry)
    if not installed:
        return None
    # JRC patches permanent water (lakes, wide river channels) with a constant 1 m in every
    # return period. That is a fill value, not a flood depth, so it must not become a flat curve.
    sampled = [e["depth_ft"] * FT for e in events if e["status"] == "sampled"]
    if len(sampled) == len(JRC_RETURN_PERIODS) and all(abs(d - PERMANENT_WATER_FILL_M) < 1e-6 for d in sampled):
        for e in events:
            e.update(depth_ft=None, status="permanent_water")
        return {"source": "jrc", "source_url": JRC_SOURCE_URL, "tile": tile, "events": events,
                "suspect_depth": False, "permanent_water": True}
    suspect = False
    mask = sorted((JRC_DIR / "Spurious_Depths").glob(f"ID*_{tile}_spurious_depth_areas.tif"))
    if mask:
        try:
            import rasterio
            with rasterio.open(mask[0]) as raster:
                suspect = int(next(raster.sample([(lon, lat)]))[0]) == 1
        except Exception as exc:
            print(f"Could not read {mask[0]}: {exc}")
    return {"source": "jrc", "source_url": JRC_SOURCE_URL, "tile": tile, "events": events, "suspect_depth": suspect}


def _has_depth(result: dict | None) -> bool:
    return bool(result) and any(e["status"] == "sampled" for e in result["events"])


def best_flood_depths(lat: float, lon: float) -> dict:
    """The most detailed source with a depth at this point, plus what was checked.

    Returns {"source": key or None, "source_url", "tile", "events", "checked": [...]}.
    Each event: {"frequency_pct", "depth_ft", "status"}. With no source, "events" is [].
    """
    checked = []
    twdb = twdb_depths(lat, lon)
    if _has_depth(twdb):
        return {**twdb, "checked": checked}
    checked.append("TWDB: no mapped depth" if twdb else "TWDB: no tile installed here")
    try:
        fema = fema_depths(lat, lon)
    except Exception as exc:
        fema = None
        checked.append(f"FEMA BLE: service unavailable ({type(exc).__name__})")
    if _has_depth(fema):
        return {**fema, "checked": checked}
    if fema is not None:
        checked.append("FEMA BLE: no mapped depth (outside its study areas or flood extent)")
    jrc = jrc_depths(lat, lon)
    if _has_depth(jrc):
        return {**jrc, "checked": checked}
    checked.append("JRC: permanent water (lake or river channel), not a flood depth" if jrc and jrc.get("permanent_water")
                   else "JRC: no mapped river flood depth" if jrc else "JRC: no tile installed here")
    return {"source": None, "source_url": None, "tile": None, "events": [], "checked": checked}
