"""Download the JRC global river flood hazard map tiles that cover the US.

The JRC (Copernicus GloFAS) maps give river flood depth in meters at ~90 m for the
10-, 20-, 50-, 75-, 100-, 200- and 500-year floods. They are the nationwide fallback
behind TWDB and FEMA BLE in flood_sources.py. Tiles are 10 x 10 degrees, named by
their north-west corner (e.g. ID38_N30_W100); ocean-only tiles do not exist.

  CONUS  about 1.1 GB for all seven floods (11 tiles)
  AK, HI, PR can be added with --region.

Also downloads each tile's "spurious depth" mask (areas JRC flags for unrealistic
depths). Output: data/jrc/RP<years>/<tile>_RP<years>_depth.tif,
data/jrc/Spurious_Depths/<tile>_spurious_depth_areas.tif and data/jrc/manifest.json
with URLs, sizes and SHA256 hashes. Finished files are skipped on reruns.

Licence: Open Data Commons Open Database License v1.0. Cite: Baugh et al. (2024),
Modelled flood inundation for different return period scenarios at the global scale,
European Commission, Joint Research Centre (JRC).

Run: python prepare_jrc_data.py [--region CONUS,AK,HI,PR] [--force]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import urllib.request

BASE = "https://jeodpp.jrc.ec.europa.eu/ftp/jrc-opendata/CEMS-GLOFAS/flood_hazard/"
OUT = Path(__file__).resolve().parent / "data" / "jrc"
RETURN_PERIODS = (10, 20, 50, 75, 100, 200, 500)
MAX_BYTES = 300_000_000
USER_AGENT = "NDApp-jrc-flood-download/1.0"
# North-west tile corners (north latitude, west longitude) for each region.
REGIONS = {
    "CONUS": [(n, w) for n in (30, 40, 50) for w in (130, 120, 110, 100, 90, 80, 70)],
    "AK": [(n, w) for n in (60, 70, 80) for w in (180, 170, 160, 150, 140, 130)],
    "HI": [(30, 170), (30, 160)],
    "PR": [(20, 70)],
}


def tile_key(north: int, west: int) -> str:
    return f"N{north:02d}_W{west:03d}"


def listing(folder: str) -> list[str]:
    """Tile file names in one JRC directory listing."""
    request = urllib.request.Request(BASE + folder, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        html = response.read(5_000_000).decode("utf-8", "replace")
    return sorted(set(re.findall(r'href="(ID\d+_[NS]\d{2}_[EW]\d{3}_[A-Za-z0-9_]+\.tif)"', html)))


def download(url: str, path: Path) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(path.suffix + ".part")
    sha, size = hashlib.sha256(), 0
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response, partial.open("wb") as out:
        while chunk := response.read(1 << 20):
            size += len(chunk)
            if size > MAX_BYTES:
                raise ValueError(f"{url} exceeds {MAX_BYTES} bytes")
            sha.update(chunk)
            out.write(chunk)
    if not size:
        raise ValueError(f"{url} was empty")
    partial.replace(path)
    return {"url": url, "bytes": size, "sha256": sha.hexdigest()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--region", default="CONUS", help="Comma-separated: " + ", ".join(REGIONS))
    parser.add_argument("--force", action="store_true", help="Download again even if a file exists")
    args = parser.parse_args()
    wanted = set()
    for region in args.region.upper().split(","):
        if region not in REGIONS:
            parser.error(f"Unknown region {region}")
        wanted.update(tile_key(n, w) for n, w in REGIONS[region])
    manifest_path = OUT / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {"files": {}}
    folders = [(f"RP{rp}/", f"_RP{rp}_depth.tif") for rp in RETURN_PERIODS] + [("Spurious_Depths/", "_spurious_depth_areas.tif")]
    for folder, suffix in folders:
        names = [name for name in listing(folder)
                 if name.endswith(suffix) and re.search(r"_([NS]\d{2}_[EW]\d{3})_", name).group(1) in wanted]
        for name in sorted(names):
            path = OUT / folder / name
            relative = f"{folder}{name}"
            if path.is_file() and not args.force and relative in manifest["files"]:
                continue
            print(f"Downloading {relative}")
            manifest["files"][relative] = download(BASE + relative, path)
            manifest.update(source=BASE, licence="ODbL-1.0", updated_at=datetime.now(timezone.utc).isoformat())
            manifest_path.write_text(json.dumps(manifest, indent=1) + "\n")
    total = sum(f["bytes"] for f in manifest["files"].values())
    print(f"JRC flood tiles ready: {len(manifest['files'])} files, {total / 1e9:.2f} GB")


if __name__ == "__main__":
    main()
