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
        flood_sources._flood_zone_context.cache_clear()
        self.addCleanup(flood_sources._flood_zone_context.cache_clear)
        self.tmp = tempfile.TemporaryDirectory()
        self.jrc = Path(self.tmp.name)
        patcher = patch.object(flood_sources, "JRC_DIR", self.jrc)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Tests never reach JRC's server unless a test turns remote reads on with fakes.
        remote = patch.object(flood_sources, "JRC_REMOTE", False)
        remote.start()
        self.addCleanup(remote.stop)
        flood_sources._jrc_remote_read.cache_clear()
        self.addCleanup(flood_sources._jrc_remote_read.cache_clear)
        self.addCleanup(self.tmp.cleanup)
        # The FEMA flood-zone fallback is offline by default: no digital map at the point.
        zone = patch("risk_context.flood_zone_context", return_value={"zones": []})
        self.zone = zone.start()
        self.addCleanup(zone.stop)

    def set_zone(self, zone, subtype=None, sfha=None, depth=None, unit="Feet"):
        self.zone.return_value = {"zones": [{"zone": zone, "subtype": subtype, "special_flood_hazard_area": sfha,
                                             "mapped_depth": depth, "length_unit": unit}]}

    def nothing_else(self):
        """TWDB, FEMA BLE and JRC all have nothing, so the zone fallback decides."""
        return (patch("server.lookup", return_value=TWDB_NONE),
                patch.object(flood_sources, "fetch_json", return_value=fema_payload()))

    def test_zone_ae_gives_the_1pct_chance_of_any_flooding_as_one_bounded_level(self):
        self.set_zone("AE", sfha=True)
        lookup, fema = self.nothing_else()
        with lookup, fema:
            result = disaster_at("flood", 38.5949, -121.507)
        self.assertEqual(result["flood_source"], "fema_zone")
        self.assertEqual([(p["frequency_pct"], p["severity"]) for p in result["points"]], [(1.0, 0.0)])
        self.assertTrue(result["observed_bounds_only"])
        self.assertEqual(dict(result["details"])["Flood zone"], "AE")
        self.assertIn("any flooding", result["notes"][0])
        self.assertIn("JRC: no tile installed here", dict(result["details"])["More detailed sources checked"])

    def test_zone_ao_uses_femas_own_mapped_depth(self):
        self.set_zone("AO", sfha=True, depth=2)
        lookup, fema = self.nothing_else()
        with lookup, fema:
            result = disaster_at("flood", 30.0, -90.0)
        self.assertAlmostEqual(result["points"][0]["severity"], 2 * .3048)
        self.assertIn("Zone AO", result["notes"][0])

    def test_shaded_x_is_the_0_2pct_flood_and_unshaded_x_is_unavailable(self):
        self.set_zone("X", subtype="0.2 PCT ANNUAL CHANCE FLOOD HAZARD", sfha=False)
        lookup, fema = self.nothing_else()
        with lookup, fema:
            shaded = disaster_at("flood", 30.0, -90.0)
        self.assertEqual([(p["frequency_pct"], p["severity"]) for p in shaded["points"]], [(0.2, 0.0)])
        self.assertTrue(any("between 0.2% and 1%" in note for note in shaded["notes"]))
        flood_sources._flood_zone_context.cache_clear()
        self.set_zone("X", subtype="AREA OF MINIMAL FLOOD HAZARD", sfha=False)
        lookup, fema = self.nothing_else()
        with lookup, fema:
            minimal = disaster_at("flood", 30.0, -90.0)
        self.assertEqual((minimal["frequency_bound"], minimal["points"][0]["frequency_pct"]), ("upper", 0.2))
        self.assertIn("minimal hazard", minimal["bound_basis"])
        flood_sources._flood_zone_context.cache_clear()
        self.set_zone("D", sfha=False)
        lookup, fema = self.nothing_else()
        with lookup, fema:
            self.assertIn("not determined", disaster_at("flood", 30.0, -90.0)["reason"])

    def test_zone_is_only_a_last_resort(self):
        self.set_zone("AE", sfha=True)
        self.install_jrc([0.4, 0.5, 0.6, 0.65, 0.7, 0.8, 1.1])
        lookup, fema = self.nothing_else()
        with lookup, fema:
            result = disaster_at("flood", 29.0, -96.0)
        self.assertEqual(result["flood_source"], "jrc", "a high-risk zone agrees with JRC, so JRC's curve is used")
        self.assertTrue(any("ignores levees" in note for note in result["notes"]))

    def test_jrc_is_not_used_behind_a_levee(self):
        # New Orleans: JRC shows 10 ft in a 10-year flood; FEMA maps reduced risk due to levee.
        self.set_zone("X", subtype="AREA WITH REDUCED FLOOD RISK DUE TO LEVEE", sfha=False)
        self.install_jrc([3.0, 3.7, 4.5, 4.9, 5.1, 5.7, 6.5])
        lookup, fema = self.nothing_else()
        with lookup, fema:
            result = disaster_at("flood", 29.97, -90.07)
        self.assertEqual((result["flood_source"], result["frequency_bound"]), ("fema_zone", "upper"))
        self.assertEqual([(p["frequency_pct"], p["severity"]) for p in result["points"]], [(1.0, 0.0)], "below 1%: levee")
        checked = dict(result["details"])["More detailed sources checked"]
        self.assertIn("JRC: not used", checked)
        self.assertIn("reduced flood risk due to levee", checked)

    def test_jrc_in_shaded_x_falls_back_to_the_zone(self):
        self.set_zone("X", subtype="0.2 PCT ANNUAL CHANCE FLOOD HAZARD", sfha=False)
        self.install_jrc([0.4, 0.5, 0.6, 0.65, 0.7, 0.8, 1.1])
        lookup, fema = self.nothing_else()
        with lookup, fema:
            result = disaster_at("flood", 29.0, -96.0)
        self.assertEqual(result["flood_source"], "fema_zone")
        self.assertEqual([p["frequency_pct"] for p in result["points"]], [0.2])

    def test_jrc_is_kept_with_a_warning_when_the_zone_cannot_be_checked(self):
        self.zone.side_effect = ConnectionResetError("reset")
        self.install_jrc([0.4, 0.5, 0.6, 0.65, 0.7, 0.8, 1.1])
        lookup, fema = self.nothing_else()
        with lookup, fema, patch("time.sleep"):
            result = disaster_at("flood", 29.0, -96.0)
        self.assertEqual(result["flood_source"], "jrc")
        self.assertTrue(any("not screened for levees" in note for note in result["notes"]))
        self.assertEqual(self.zone.call_count, 5, "five attempts before giving up")

    def test_zone_service_resets_are_retried_then_reported(self):
        self.set_zone("AE", sfha=True)
        ok = self.zone.return_value
        self.zone.side_effect = [ConnectionResetError("reset"), ok]
        lookup, fema = self.nothing_else()
        with lookup, fema, patch("time.sleep"):
            self.assertEqual(disaster_at("flood", 30.0, -90.0)["flood_source"], "fema_zone")
        flood_sources._flood_zone_context.cache_clear()
        self.zone.side_effect = ConnectionResetError("reset")
        lookup, fema = self.nothing_else()
        with lookup, fema, patch("time.sleep"):
            result = disaster_at("flood", 30.0, -90.0)
        self.assertIn("FEMA flood zone: service unavailable", result["reason"])

    def test_dry_twdb_gives_an_upper_bound_before_the_zone(self):
        self.set_zone("X", subtype="AREA OF MINIMAL FLOOD HAZARD", sfha=False)
        with patch("server.lookup", return_value=TWDB_DRY),                 patch.object(flood_sources, "fetch_json", return_value=fema_payload()):
            result = disaster_at("flood", 29.6, -98.7)
        self.assertEqual((result["flood_source"], result["frequency_bound"]), ("twdb", "upper"))
        self.assertEqual(result["points"][0]["frequency_pct"], 0.2)
        self.assertIn("500-year", result["bound_basis"])
        self.assertIn("below 0.2% a year", result["notes"][0])

    def test_dry_jrc_gives_a_river_only_upper_bound_where_fema_has_nothing(self):
        self.set_zone("D", sfha=False)
        self.install_jrc([-9999.0] * 7)
        lookup, fema = self.nothing_else()
        with lookup, fema:
            result = disaster_at("flood", 29.0, -96.0)
        self.assertEqual((result["flood_source"], result["frequency_bound"]), ("jrc", "upper"))
        self.assertIn("heavy-rain or coastal", result["bound_basis"])

    def test_upper_bound_trigger_comparison_says_so(self):
        from api_v1 import comparison
        self.set_zone("X", subtype="AREA OF MINIMAL FLOOD HAZARD", sfha=False)
        lookup, fema = self.nothing_else()
        with lookup, fema:
            curve = disaster_at("flood", 30.0, -90.0)
        result = comparison(curve, 10000, threshold=0.5)
        self.assertTrue(any(a.startswith("Upper bound only") for a in result["assumptions"]))
        self.assertEqual((result["custom_trigger"]["method"], result["custom_trigger"]["bound"]), ("bounded", "upper"))
        self.assertEqual(result["custom_trigger"]["frequency_pct"]["maximum"], 0.2)

    def test_damage_table_has_no_depths_for_a_bound(self):
        from server import depth_scenarios
        self.set_zone("X", subtype="AREA OF MINIMAL FLOOD HAZARD", sfha=False)
        lookup, fema = self.nothing_else()
        with lookup, fema:
            table = depth_scenarios(30.0, -90.0)
        self.assertEqual((table["frequency_bound"], table["bound_pct"]), ("upper", 0.2))
        self.assertTrue(all(e == {"depth_ft": None, "status": "no_mapped_depth"} for e in table["events"].values()))

    def test_zone_level_is_bounded_never_extrapolated(self):
        from custom_trigger import custom_trigger_level, custom_trigger_note
        levels = [{"severity": 0.0, "minimum": 1.0, "maximum": 1.0}]
        above = custom_trigger_level(levels, 0.5, extrapolate=False, zone=True)
        self.assertEqual((above["method"], above["bound"], above["maximum"]), ("bounded", "upper", 1.0))
        self.assertIn("this point has a single level", custom_trigger_note(above, "m"))

    def test_damage_table_shows_zone_flooding_without_a_fake_zero_depth(self):
        from server import depth_scenarios
        self.set_zone("AE", sfha=True)
        lookup, fema = self.nothing_else()
        with lookup, fema:
            table = depth_scenarios(30.0, -90.0)
        self.assertEqual(table["source"], "fema_zone")
        self.assertEqual(table["events"]["1"], {"depth_ft": None, "status": "any_flooding"})
        self.assertEqual(table["events"]["0.2"]["status"], "any_flooding", "the 0.2% flood reaches wherever the 1% one does")
        self.assertEqual(table["events"]["10"]["status"], "not_in_source")
        self.assertEqual((table["zone"], table["zone_kind"]), ("AE", "sfha"))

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

    def remote_jrc(self, tiles=("N50_W100",), mask=True):
        """Turn remote JRC reads on, with a fake server catalog listing the given tiles."""
        catalog = {f"RP{rp}": {t: f"ID36_{t}_RP{rp}_depth.tif" for t in tiles} for rp in flood_sources.JRC_RETURN_PERIODS}
        catalog["Spurious_Depths"] = {t: f"ID36_{t}_spurious_depth_areas.tif" for t in tiles} if mask else {}
        return (patch.object(flood_sources, "JRC_REMOTE", True),
                patch.object(flood_sources, "_jrc_remote_catalog", return_value=catalog))

    def test_listing_ignores_jrcs_reclassified_depth_files(self):
        # Each JRC folder also lists "_depth_reclass.tif" (depths rounded into classes); reading
        # it instead of the depth file gave 2.0 m where the real depth was 1.61 m.
        html = ('<a href="ID38_N30_W100_RP10_depth_reclass.tif">x</a><a href="ID38_N30_W100_RP10_depth.tif">x</a>'
                '<a href="copyright.txt">x</a><a href="ID36_N50_W100_RP10_depth.tif">x</a>')
        self.assertEqual(flood_sources._parse_jrc_listing(html, "RP10"),
                         {"N30_W100": "ID38_N30_W100_RP10_depth.tif", "N50_W100": "ID36_N50_W100_RP10_depth.tif"})
        mask = '<a href="ID36_N50_W100_spurious_depth_areas.tif">x</a>'
        self.assertEqual(flood_sources._parse_jrc_listing(mask, "Spurious_Depths"),
                         {"N50_W100": "ID36_N50_W100_spurious_depth_areas.tif"})

    def test_remote_jrc_fills_points_with_no_installed_tile(self):
        self.set_zone("AE", sfha=True)
        depths = dict(zip(flood_sources.JRC_RETURN_PERIODS, [0.4, 0.5, 0.6, 0.65, 0.7, 0.8, 1.1]))
        sample = lambda path, lat, lon: depths[int(path.rsplit("_RP", 1)[1].split("_")[0])]
        on, catalog = self.remote_jrc()
        lookup, fema = self.nothing_else()
        with on, catalog, lookup, fema, patch.object(flood_sources, "_sample", side_effect=sample) as read, \
                patch.object(flood_sources, "_sample_mask", return_value=False):
            result = disaster_at("flood", 44.4, -99.3)
        self.assertEqual(result["flood_source"], "jrc")
        self.assertEqual(len(result["points"]), 7)
        self.assertTrue(all(call.args[0].startswith("/vsicurl/https://jeodpp.jrc.ec.europa.eu/") for call in read.call_args_list))

    def test_remote_jrc_dry_point_gives_the_river_only_bound(self):
        # The South Dakota click that started this: no TWDB, no BLE, Zone D, dry in JRC's 500-year flood.
        self.set_zone("D", sfha=False)
        on, catalog = self.remote_jrc()
        lookup, fema = self.nothing_else()
        with on, catalog, lookup, fema, patch.object(flood_sources, "_sample", return_value=None), \
                patch.object(flood_sources, "_sample_mask", return_value=False):
            result = disaster_at("flood", 44.425862, -99.316406)
        self.assertEqual((result["flood_source"], result["frequency_bound"]), ("jrc", "upper"))
        self.assertEqual(result["points"][0]["frequency_pct"], 0.2)

    def test_jrc_server_failure_is_reported_and_not_cached(self):
        self.set_zone("D", sfha=False)
        on, catalog = self.remote_jrc()
        lookup, fema = self.nothing_else()
        with on, catalog, lookup, fema, patch.object(flood_sources, "_sample", side_effect=OSError("timeout")):
            result = disaster_at("flood", 44.4, -99.3)
        self.assertEqual((result["status"], result["points"]), ("unavailable", []), "an outage is never 'no flooding'")
        self.assertIn("JRC: server unavailable", result["reason"])
        lookup, fema = self.nothing_else()
        with on, catalog, lookup, fema, patch.object(flood_sources, "_sample", return_value=None), \
                patch.object(flood_sources, "_sample_mask", return_value=False):
            self.assertEqual(disaster_at("flood", 44.4, -99.3)["frequency_bound"], "upper", "the failure was not cached")

    def test_a_failed_mask_read_only_drops_the_caution(self):
        self.set_zone("AE", sfha=True)
        on, catalog = self.remote_jrc()
        lookup, fema = self.nothing_else()
        with on, catalog, lookup, fema, patch.object(flood_sources, "_sample", return_value=0.5), \
                patch.object(flood_sources, "_sample_mask", side_effect=OSError("404")):
            result = disaster_at("flood", 44.4, -99.3)
        self.assertEqual(result["flood_source"], "jrc")

    def test_no_remote_tile_says_no_map_for_this_area(self):
        on, catalog = self.remote_jrc(tiles=())
        lookup, fema = self.nothing_else()
        with on, catalog, lookup, fema:
            result = disaster_at("flood", 39.7, -105.0)
        self.assertEqual((result["status"], result["points"]), ("unavailable", []))
        self.assertIn("JRC: no map for this area", result["reason"])

    def test_an_installed_tile_is_used_before_the_server(self):
        self.install_jrc([0.4, 0.5, 0.6, 0.65, 0.7, 0.8, 1.1])
        on, catalog = self.remote_jrc(tiles=("N30_W100",))
        with on, catalog as remote, patch("server.lookup", return_value=TWDB_NONE), \
                patch.object(flood_sources, "fetch_json", return_value=fema_payload()):
            result = disaster_at("flood", 29.0, -96.0)
        remote.assert_not_called()
        self.assertEqual(result["flood_source"], "jrc")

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
