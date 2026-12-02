"""Pick one flood-depth source per point: the most detailed one that has a depth there.

Order (most to least detailed):
  1. TWDB 2025 combined-peril rasters (installed Texas tiles, 3 m, 4 floods)
  2. FEMA Base Level Engineering depths (USGS-hosted service, mostly TX/OK, 2 floods)
  3. JRC global river flood maps (~90 m, 7 floods, rivers only): installed tiles first,
     otherwise read remotely from JRC's server, a few kilobytes per point, no download
  4. FEMA flood zone (National Flood Hazard Layer), last resort: no depth curve, only
     which flood reaches the point. Zones A/AE/AO/V/VE...: the 1%-a-year flood does
     (0 m = any flooding; AO zones carry FEMA's own 1% depth). Shaded Zone X: the
     0.2%-a-year flood does. Typed depths then get bounds, never extrapolation.

A point's curve always comes from ONE source. The sources come from different
models and disagree (a 50-point San Antonio test found 1% depths about 1 ft apart
and typed-depth odds often 10x apart), so mixing them would give a slope that
reflects the disagreement rather than the flood. Each result names its source.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import math
import os
from pathlib import Path
import re
import threading
import urllib.request
from urllib.parse import urlencode

from hazard_providers import fetch_json

ROOT = Path(__file__).resolve().parent
JRC_DIR = ROOT / "data" / "jrc"
JRC_RETURN_PERIODS = (10, 20, 50, 75, 100, 200, 500)
JRC_SOURCE_URL = "https://jeodpp.jrc.ec.europa.eu/ftp/jrc-opendata/CEMS-GLOFAS/flood_hazard/"
# JRC's tiles are internally tiled GeoTIFFs (256 px blocks) on a server that honours HTTP
# range requests, so GDAL can read one point's block without downloading the ~15 MB file
# (tested 2026-12-01: about 2 s to open a tile, 0.3 s per read). Set NDAPP_JRC_REMOTE=0
# to use installed tiles only.
JRC_REMOTE = os.environ.get("NDAPP_JRC_REMOTE", "1") != "0"
JRC_GDAL_ENV = {"GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR", "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif",
                "GDAL_HTTP_TIMEOUT": "20", "GDAL_HTTP_MAX_RETRY": "2", "GDAL_HTTP_RETRY_DELAY": "1",
                "GDAL_HTTP_USERAGENT": "NDApp-flood-lookup/1.0", "VSI_CACHE": "TRUE"}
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
            "coverage": "Worldwide land tiles (read from JRC's server); larger rivers only (no heavy-rain or coastal flooding); ~90 m cells",
            "model": "Copernicus GloFAS river flood hazard maps (LISFLOOD-FP)"},
    "fema_zone": {"name": "FEMA National Flood Hazard Layer flood zone", "short": "FEMA flood zone",
                  "coverage": "FEMA's digital flood maps; regulatory zones, not a depth model",
                  "model": "Flood zone designation (which annual-chance flood reaches the point)"},
}
# FEMA zone kinds whose meaning rules out JRC's (levee-unaware) river flooding at the point.
JRC_CONTRADICTED_BY = ("levee", "minimal", "shaded_x")
# Source order, most detailed first; areas keep only the first one present.
SOURCE_ORDER = ("twdb", "fema", "jrc", "fema_zone")
# FEMA's "special flood hazard area" zones: the 1%-annual-chance flood reaches them.
SFHA_PREFIXES = ("A", "V")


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


class JRCUnavailable(RuntimeError):
    """JRC's server could not be reached or read; never treated as "no flooding"."""


def _jrc_file(rp: int, tile: str) -> Path | None:
    matches = sorted((JRC_DIR / f"RP{rp}").glob(f"ID*_{tile}_RP{rp}_depth.tif"))
    return matches[0] if matches else None


_jrc_ids: dict | None = None
_jrc_ids_lock = threading.Lock()


JRC_FOLDERS = tuple(f"RP{rp}" for rp in JRC_RETURN_PERIODS) + ("Spurious_Depths",)


def _jrc_file_suffix(folder: str) -> str:
    return "_spurious_depth_areas.tif" if folder == "Spurious_Depths" else f"_{folder}_depth.tif"


def _parse_jrc_listing(html: str, folder: str) -> dict:
    """{tile: file name} for the exact depth (or mask) files. Each folder also holds
    "_depth_reclass.tif" files with depths rounded into classes, which must not be read."""
    suffix = re.escape(_jrc_file_suffix(folder))
    return {tile: name for name, tile in re.findall(rf'href="(ID\d+_([NS]\d{{2}}_[EW]\d{{3}}){suffix})"', html)}


def _jrc_listing(folder: str) -> dict:
    """{tile: remote file name} in one JRC folder; raises JRCUnavailable on failure."""
    request = urllib.request.Request(f"{JRC_SOURCE_URL}{folder}/", headers={"User-Agent": JRC_GDAL_ENV["GDAL_HTTP_USERAGENT"]})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            html = response.read(5_000_000).decode("utf-8", "replace")
    except OSError as exc:
        raise JRCUnavailable(f"JRC file list: {type(exc).__name__}") from exc
    files = _parse_jrc_listing(html, folder)
    if not files:
        raise JRCUnavailable(f"JRC file list for {folder} was empty")
    return files


def _jrc_remote_catalog() -> dict:
    """{folder: {tile: file name}} for the seven floods and the spurious-depth masks.

    Fetched once per process (eight small directory pages, in parallel); a failed fetch
    raises JRCUnavailable and is retried on the next lookup.
    """
    global _jrc_ids
    with _jrc_ids_lock:
        if _jrc_ids is None:
            with ThreadPoolExecutor(max_workers=len(JRC_FOLDERS)) as pool:
                _jrc_ids = dict(zip(JRC_FOLDERS, pool.map(_jrc_listing, JRC_FOLDERS)))
        return _jrc_ids


def _jrc_paths(tile: str) -> tuple[dict, str | Path | None, bool] | None:
    """({rp: depth raster or None}, spurious-depth mask or None, remote) for a tile,
    or None if JRC has no tile here.

    An installed tile is used first (fast, works offline); otherwise the remote file is read in place.
    """
    local = {rp: _jrc_file(rp, tile) for rp in JRC_RETURN_PERIODS}
    if any(local.values()):
        mask = sorted((JRC_DIR / "Spurious_Depths").glob(f"ID*_{tile}_spurious_depth_areas.tif"))
        return local, (mask[0] if mask else None), False
    if not JRC_REMOTE:
        return None
    catalog = _jrc_remote_catalog()
    url = lambda folder: (f"/vsicurl/{JRC_SOURCE_URL}{folder}/{catalog[folder][tile]}"
                          if tile in catalog[folder] else None)
    paths = {rp: url(f"RP{rp}") for rp in JRC_RETURN_PERIODS}
    if not any(paths.values()):
        return None  # ocean-only or outside JRC's maps
    return paths, url("Spurious_Depths"), True


def _sample(path, lat: float, lon: float) -> float | None:
    import rasterio
    with rasterio.Env(**JRC_GDAL_ENV), rasterio.open(path) as raster:
        if not (raster.bounds.left <= lon < raster.bounds.right and raster.bounds.bottom <= lat < raster.bounds.top):
            return None
        value = next(raster.sample([(lon, lat)], masked=True))[0]
        if getattr(value, "mask", False):
            return None
        value = float(value)
        return value if math.isfinite(value) and value > 0 else None


def _sample_mask(path, lat: float, lon: float) -> bool:
    import rasterio
    with rasterio.Env(**JRC_GDAL_ENV), rasterio.open(path) as raster:
        return int(next(raster.sample([(lon, lat)]))[0]) == 1


@lru_cache(maxsize=1024)
def _jrc_remote_read(paths: tuple, mask, lat: float, lon: float) -> tuple:
    """Read the listed floods (None = JRC has no file for that flood) and the mask in parallel.

    Any failed depth read raises JRCUnavailable and is not cached: a curve with a missing
    flood could look drier than JRC's map is. A failed mask read only drops the caution.
    """
    present = [p for p in paths if p]
    with ThreadPoolExecutor(max_workers=len(present) + 1) as pool:
        futures = {p: pool.submit(_sample, p, lat, lon) for p in present}
        mask_future = pool.submit(_sample_mask, mask, lat, lon) if mask else None
        try:
            values = {p: f.result() for p, f in futures.items()}
        except Exception as exc:
            raise JRCUnavailable(f"JRC server read: {type(exc).__name__}") from exc
        suspect = False
        if mask_future:
            try:
                suspect = mask_future.result()
            except Exception as exc:
                print(f"Could not read {mask}: {exc}")
    return tuple((p is not None, values.get(p)) for p in paths), suspect


def jrc_depths(lat: float, lon: float) -> dict | None:
    """JRC depths for the 7 return periods, or None when JRC has no tile here.

    Raises JRCUnavailable when the tile exists only remotely and JRC's server cannot be read.
    """
    tile = jrc_tile(lat, lon)
    found = _jrc_paths(tile)
    if found is None:
        return None
    paths, mask, remote = found
    events, suspect = [], False
    if remote:
        reads, suspect = _jrc_remote_read(tuple(paths[rp] for rp in JRC_RETURN_PERIODS), mask, round(lat, 6), round(lon, 6))
        for rp, (exists, depth_m) in zip(JRC_RETURN_PERIODS, reads):
            events.append({"frequency_pct": 100 / rp, "depth_ft": None if depth_m is None else depth_m / FT,
                           "status": _depth_ft_status(depth_m) if exists else "not_installed"})
    else:
        for rp in JRC_RETURN_PERIODS:
            path = paths[rp]
            entry = {"frequency_pct": 100 / rp, "depth_ft": None, "status": "not_installed"}
            if path:
                try:
                    depth_m = _sample(path, lat, lon)
                    entry.update(depth_ft=None if depth_m is None else depth_m / FT, status=_depth_ft_status(depth_m))
                except Exception as exc:  # one damaged tile must not hide the others
                    print(f"Could not read {path}: {exc}")
                    entry["status"] = "read_error"
            events.append(entry)
    # JRC patches permanent water (lakes, wide river channels) with a constant 1 m in every
    # return period. That is a fill value, not a flood depth, so it must not become a flat curve.
    sampled = [e["depth_ft"] * FT for e in events if e["status"] == "sampled"]
    if len(sampled) == len(JRC_RETURN_PERIODS) and all(abs(d - PERMANENT_WATER_FILL_M) < 1e-6 for d in sampled):
        for e in events:
            e.update(depth_ft=None, status="permanent_water")
        return {"source": "jrc", "source_url": JRC_SOURCE_URL, "tile": tile, "events": events,
                "suspect_depth": False, "permanent_water": True, "remote": remote}
    if not remote and mask:
        try:
            suspect = _sample_mask(mask, lat, lon)
        except Exception as exc:
            print(f"Could not read {mask}: {exc}")
    return {"source": "jrc", "source_url": JRC_SOURCE_URL, "tile": tile, "events": events,
            "suspect_depth": suspect, "remote": remote}


def _zone_kind(zone: dict) -> str:
    name = (zone.get("zone") or "").strip().upper()
    subtype = (zone.get("subtype") or "").upper()
    if zone.get("special_flood_hazard_area") or (zone.get("special_flood_hazard_area") is None and name.startswith(SFHA_PREFIXES)):
        return "sfha"
    if name == "X" and "LEVEE" in subtype:
        return "levee"  # "area with reduced flood risk due to levee"
    if name == "X" and "0.2 PCT" in subtype:
        return "shaded_x"
    if name == "X":
        return "minimal"
    return "undetermined"  # D, open water, area not included


@lru_cache(maxsize=512)
def _flood_zone_context(lat: float, lon: float, attempts: int = 5) -> dict:
    """FEMA's NFHL resets some connections outright (seen 2026-11-30); retry before giving up.
    Failures raise and are therefore not cached."""
    import time
    from risk_context import flood_zone_context
    for attempt in range(attempts):
        try:
            return flood_zone_context(lat, lon)
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.5 * (attempt + 1))


def fema_zone_levels(lat: float, lon: float) -> dict:
    """The highest-hazard FEMA flood zone at the point, as at most one curve level."""
    from risk_context import FEMA_LAYER
    context = _flood_zone_context(round(lat, 6), round(lon, 6))
    rank = {"sfha": 0, "shaded_x": 1, "levee": 2, "minimal": 3, "undetermined": 4}
    zones = sorted(context.get("zones") or [], key=lambda z: rank[_zone_kind(z)])
    result = {"source": "fema_zone", "source_url": "https://msc.fema.gov/portal/home", "tile": None,
              "events": [], "zone": None, "zone_kind": None, "zone_layer": FEMA_LAYER}
    if not zones:
        return result
    zone = zones[0]
    kind = _zone_kind(zone)
    result.update(zone=zone["zone"], zone_subtype=zone.get("subtype"), zone_kind=kind)
    if kind == "sfha":
        depth = zone.get("mapped_depth")
        feet = (zone.get("length_unit") or "").lower().startswith("feet")
        if zone["zone"].strip().upper() == "AO" and feet and isinstance(depth, (int, float)) and depth > 0:
            result["events"] = [{"frequency_pct": 1.0, "depth_ft": float(depth), "status": "sampled"}]
        else:
            result["events"] = [{"frequency_pct": 1.0, "depth_ft": 0.0, "status": "any_flooding"}]
    elif kind == "shaded_x":
        result["events"] = [{"frequency_pct": 0.2, "depth_ft": 0.0, "status": "any_flooding"}]
    return result


def _has_depth(result: dict | None) -> bool:
    return bool(result) and any(e["status"] in ("sampled", "any_flooding") for e in result["events"])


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
    jrc_error = None
    try:
        jrc = jrc_depths(lat, lon)
    except JRCUnavailable as exc:
        jrc, jrc_error = None, str(exc)
    zone = None
    if _has_depth(jrc):
        # JRC's model ignores levees and other flood defenses, so behind them it floods land
        # that rarely floods (New Orleans: 10 ft in a 10-year flood). Check FEMA's zone first:
        # where FEMA maps reduced risk (levee), minimal hazard or only the 0.2% flood, JRC's
        # frequent deep flooding contradicts it and is not used.
        try:
            zone = fema_zone_levels(lat, lon)
        except Exception:
            return {**jrc, "checked": checked, "levee_check": "unavailable"}
        if zone["zone_kind"] not in JRC_CONTRADICTED_BY:
            return {**jrc, "checked": checked, "levee_check": zone["zone_kind"] or "no_map"}
        subtype = f" ({zone['zone_subtype'].lower()})" if zone.get("zone_subtype") else ""
        checked.append(f"JRC: not used; it shows river flooding here, but FEMA maps Zone {zone['zone']}{subtype}, "
                       "and JRC's model ignores levees and flood defenses")
    elif jrc_error:
        checked.append(f"JRC: server unavailable ({jrc_error}); try again later")
    else:
        checked.append("JRC: permanent water (lake or river channel), not a flood depth" if jrc and jrc.get("permanent_water")
                       else "JRC: no mapped river flood depth" if jrc
                       else "JRC: no map for this area" if JRC_REMOTE else "JRC: no tile installed here")
    if zone is None:
        try:
            zone = fema_zone_levels(lat, lon)
        except Exception as exc:
            checked.append(f"FEMA flood zone: service unavailable ({type(exc).__name__})")
    if _has_depth(zone):
        return {**zone, "checked": checked}
    bound = _upper_bound(twdb, jrc, zone)
    if zone is not None:
        checked.append({"levee": f"FEMA flood zone {zone['zone']} (reduced flood risk due to levee): FEMA gives no depth "
                                 "or annual chance behind levees; risk is lower than without them but not zero",
                        "minimal": f"FEMA flood zone {zone['zone']} (minimal hazard): outside FEMA's mapped 0.2%-a-year floodplain, "
                                   "which gives no depth or exact chance",
                        "undetermined": f"FEMA flood zone {zone['zone']}: flood risk not determined by FEMA",
                        None: "FEMA flood zone: no digital flood map here"}[zone["zone_kind"]])
    if bound:
        return {**bound, "checked": checked}
    return {"source": None, "source_url": None, "tile": None, "events": [], "checked": checked}


def _dry_at_500_year(result: dict | None) -> bool:
    """The map covers the point and shows no flooding even in its 0.2% (500-year) flood."""
    if not result or result.get("permanent_water"):
        return False
    rarest = min(result["events"], key=lambda e: e["frequency_pct"])
    return rarest["frequency_pct"] <= 0.2 + 1e-9 and rarest["status"] == "no_mapped_depth"


def _upper_bound(twdb, jrc, zone) -> dict | None:
    """When no source gives a level, what the maps still rule out, as an upper bound.

    A map that shows no flooding even in its 500-year flood says the chance is below
    0.2% a year; FEMA's Zone X behind an accredited levee says below 1% (the levee is
    built for the 100-year flood); FEMA's minimal-hazard Zone X says below 0.2%. The most
    informative map wins: TWDB (rain and river), then the FEMA zone, then JRC (rivers only).
    """
    def make(source, pct, basis, extra):
        urls = {"twdb": (twdb or {}).get("source_url"), "jrc": JRC_SOURCE_URL, "fema_zone": "https://msc.fema.gov/portal/home"}
        return {"source": source, "source_url": urls[source], "tile": None, "frequency_bound": "upper",
                "bound_basis": basis, **extra,
                "events": [{"frequency_pct": pct, "depth_ft": 0.0, "status": "upper_bound"}]}
    zone_info = {k: (zone or {}).get(k) for k in ("zone", "zone_subtype", "zone_kind")}
    if _dry_at_500_year(twdb):
        return make("twdb", 0.2, "TWDB shows no flooding here even in its 500-year (0.2%) flood", {"tile": twdb["tile"]})
    if zone and zone.get("zone_kind") == "levee":
        return make("fema_zone", 1.0, "FEMA maps Zone X behind a levee built for the 100-year (1%) flood", zone_info)
    if zone and zone.get("zone_kind") == "minimal":
        return make("fema_zone", 0.2, "FEMA maps Zone X (minimal hazard), outside its 500-year (0.2%) floodplain", zone_info)
    if _dry_at_500_year(jrc):
        return make("jrc", 0.2, "JRC shows no river flooding here even in its 500-year (0.2%) flood; it does not "
                    "model heavy-rain or coastal flooding", {"tile": jrc["tile"]})
    return None
