"""One flood source per point: TWDB, then FEMA BLE, then JRC; never mixed."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import flood_sources  # noqa: E402
from disaster_data import disaster_at  # noqa: E402

TWDB_DRY = {"tile": "n29w99", "events": {k: {"status": "no_mapped_depth", "depth_ft": None} for k in ("20", "10", "1", "0.2")}}
TWDB_NONE = {"tile": "n32w97", "events": {k: {"status": "not_installed", "depth_ft": None} for k in ("20", "10", "1", "0.2")}}
TWDB_WET = {"tile": "n29w99", "events": {"20": {"status": "no_mapped_depth", "depth_ft": None},
                                         "10": {"status": "sampled", "depth_ft": 2.0},
                                         "1": {"status": "sampled", "depth_ft": 4.0},
                                         "0.2": {"status": "sampled", "depth_ft": 6.0}}}


def fema_payload(one=None, fifth=None):
    value = lambda v: "NoData" if v is None else str(v)
    return {"results": [{"layerId": 12, "attributes": {"Service Pixel Value": value(one)}},
                        {"layerId": 16, "attributes": {"Service Pixel Value": value(fifth)}}]}, "sha"


def write_tile(path, value, bounds=(-100.0, 20.0, -90.0, 30.0), dtype="float32", nodata=-9999.0):
    import numpy as np
    import rasterio
    from rasterio.transform import from_bounds
    path.parent.mkdir(parents=True, exist_ok=True)
    data = np.full((10, 10), value, dtype=dtype)
    with rasterio.open(path, "w", driver="GTiff", width=10, height=10, count=1, dtype=dtype, crs="EPSG:4326",
                       transform=from_bounds(*bounds, 10, 10), nodata=nodata) as raster:
        raster.write(data, 1)


class FloodSourceTests(unittest.TestCase):
    def setUp(self):
        flood_sources._fema_identify.cache_clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.jrc = Path(self.tmp.name)
        patcher = patch.object(flood_sources, "JRC_DIR", self.jrc)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def install_jrc(self, depths_m, tile="N30_W100"):
        for rp, depth in zip(flood_sources.JRC_RETURN_PERIODS, depths_m):
            write_tile(self.jrc / f"RP{rp}" / f"ID38_{tile}_RP{rp}_depth.tif", depth)

    def test_tile_names_use_the_north_west_corner(self):
        self.assertEqual(flood_sources.jrc_tile(29.4, -98.5), "N30_W100")
        self.assertEqual(flood_sources.jrc_tile(40.0, -105.0), "N50_W110")
        self.assertEqual(flood_sources.jrc_tile(39.99, -90.0), "N40_W090")

    def test_twdb_with_a_depth_wins_without_calling_fema(self):
        with patch("server.lookup", return_value=TWDB_WET), patch.object(flood_sources, "fetch_json") as fema:
            result = disaster_at("flood", 29.4, -98.5)
        fema.assert_not_called()
        self.assertEqual(result["flood_source"], "twdb")
        self.assertEqual(sorted(p["severity"] for p in result["points"] if p["severity"]), [2 * .3048, 4 * .3048, 6 * .3048])

    def test_fema_is_used_when_twdb_is_dry_and_asks_for_a_zoomed_in_window(self):
        self.install_jrc([0.5] * 7)
        with patch("server.lookup", return_value=TWDB_DRY), \
                patch.object(flood_sources, "fetch_json", return_value=fema_payload(2.69, 3.29)) as fema:
            result = disaster_at("flood", 29.39511, -98.4964)
        url = fema.call_args[0][0]
        self.assertIn("identify?", url)
        self.assertIn("imageDisplay=100%2C100%2C96", url)
        self.assertIn("-98.4969", url, "a ~100 m window, not a wide one that returns smoothed values")
        self.assertEqual(result["flood_source"], "fema")
        self.assertEqual(sorted((p["frequency_pct"], round(p["severity"], 4)) for p in result["points"]),
                         [(0.2, round(3.29 * .3048, 4)), (1.0, round(2.69 * .3048, 4))])
        self.assertTrue(any("two points" in note for note in result["notes"]))
        self.assertIn("TWDB: no mapped depth", dict(result["details"])["More detailed sources checked"])

    def test_fema_outage_falls_back_to_jrc_and_says_so(self):
        self.install_jrc([0.4, 0.5, 0.6, 0.65, 0.7, 0.8, 1.1])
        with patch("server.lookup", return_value=TWDB_NONE), \
                patch.object(flood_sources, "fetch_json", side_effect=OSError("offline")):
            result = disaster_at("flood", 29.0, -96.0)
        self.assertEqual(result["flood_source"], "jrc")
        self.assertEqual(len(result["points"]), 7)
        self.assertAlmostEqual(min(p["frequency_pct"] for p in result["points"]), 0.2)
        self.assertIn("service unavailable", dict(result["details"])["More detailed sources checked"])
        self.assertTrue(any("larger rivers only" in note for note in result["notes"]))
        # A failed FEMA call is not cached: the next lookup tries again.
        with patch("server.lookup", return_value=TWDB_NONE), \
                patch.object(flood_sources, "fetch_json", return_value=fema_payload(1.0, 2.0)):
            self.assertEqual(disaster_at("flood", 29.0, -96.0)["flood_source"], "fema")

    def test_jrc_permanent_water_fill_is_not_a_flood_curve(self):
        self.install_jrc([1.0] * 7)
        with patch("server.lookup", return_value=TWDB_NONE), \
                patch.object(flood_sources, "fetch_json", return_value=fema_payload()):
            result = disaster_at("flood", 29.0, -96.0)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("permanent water", result["reason"])
        self.assertIn("does not establish no flood risk", result["reason"])

    def test_jrc_suspect_depth_mask_adds_a_caution(self):
        self.install_jrc([12.0, 12.5, 13.0, 13.2, 13.4, 14.0, 15.0])
        write_tile(self.jrc / "Spurious_Depths" / "ID38_N30_W100_spurious_depth_areas.tif", 1, dtype="uint8", nodata=255)
        with patch("server.lookup", return_value=TWDB_NONE), \
                patch.object(flood_sources, "fetch_json", return_value=fema_payload()):
            result = disaster_at("flood", 29.0, -96.0)
        self.assertTrue(any("possibly unrealistic depths" in note for note in result["notes"]))

    def test_nothing_anywhere_is_unavailable_not_zero(self):
        with patch("server.lookup", return_value=TWDB_NONE), \
                patch.object(flood_sources, "fetch_json", return_value=fema_payload()):
            result = disaster_at("flood", 39.7, -105.0)
        self.assertEqual((result["status"], result["points"]), ("unavailable", []))
        self.assertIn("JRC: no tile installed here", result["reason"])

    def test_damage_table_uses_the_same_single_source(self):
        from server import depth_scenarios
        self.install_jrc([0.4, 0.5, 0.6, 0.65, 0.7, 0.8, 1.1])
        with patch("server.lookup", return_value=TWDB_NONE), \
                patch.object(flood_sources, "fetch_json", return_value=fema_payload()):
            table = depth_scenarios(29.0, -96.0)
        self.assertEqual((table["source"], table["source_short"]), ("jrc", "JRC"))
        self.assertEqual(table["events"]["20"]["status"], "not_in_source", "JRC has no 5-year flood")
        self.assertAlmostEqual(table["events"]["10"]["depth_ft"], 0.4 / .3048, places=4)
        self.assertAlmostEqual(table["events"]["0.2"]["depth_ft"], 1.1 / .3048, places=4)

    def test_area_keeps_only_the_most_detailed_source(self):
        from area_hazard import area_disaster

        def provider(peril, lat, lon, site_class):
            twdb = lat < 29.5
            return {"peril": "flood", "status": "available", "flood_source": "twdb" if twdb else "jrc",
                    "notes": [], "points": [{"frequency_pct": 1, "severity": 1.0 if twdb else 9.0},
                                            {"frequency_pct": 0.2, "severity": 2.0 if twdb else 12.0}]}
        result = area_disaster(29, -99, 30, -98, "flood", provider=provider)
        self.assertTrue(any("uses TWDB depths only" in note for note in result["notes"]))
        self.assertEqual({p["severity"] for p in result["points"]}, {1.0, 2.0}, "JRC levels never enter the TWDB area curve")
        excluded = [s for s in result["area"]["samples"] if "Excluded" in (s["reason"] or "")]
        self.assertEqual(len(excluded), 15)


if __name__ == "__main__":
    unittest.main()
