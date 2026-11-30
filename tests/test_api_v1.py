import contextlib
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from jsonschema import Draft202012Validator

from api_spec import openapi_document
from api_v1 import comparison, dispatch
from server import Handler
from examples.api_client import main


def curve(peril="flood"):
    return {"status": "available", "peril": peril, "metric": "Depth", "unit": "m",
            "source_name": "Test model", "source_url": "https://example.org/model", "notes": ["Research fixture"],
            "points": [{"severity": 3, "frequency_pct": 1}, {"severity": 1, "frequency_pct": 10},
                       {"severity": None, "frequency_pct": 20}]}


class MemorySocket:
    """Exercise Python's real HTTP parser and response writer without sockets."""
    def __init__(self, request):
        self.input = io.BytesIO(request)
        self.output = bytearray()

    def makefile(self, *args):
        return self.input

    def sendall(self, data):
        self.output.extend(data)


def http_request(path, method="GET"):
    sock = MemorySocket(f"{method} {path} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode())
    with patch.object(Handler, "log_message"):
        Handler(sock, ("127.0.0.1", 12345), None)
    headers, body = bytes(sock.output).split(b"\r\n\r\n", 1)
    return int(headers.split()[1]), headers.decode(), body


class APIV1Tests(unittest.TestCase):
    def assert_contract(self, payload, path, status=200):
        spec = openapi_document()
        schema = spec["paths"][path]["get"]["responses"][str(status)]["content"]["application/json"]["schema"]
        schema = {**schema, "components": spec["components"]}
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(payload)
        json.dumps(payload, allow_nan=False)

    def test_hazard_preserves_source_missing_depth_and_inputs(self):
        with patch("api_v1.disaster_at", return_value=curve()) as provider:
            status, payload = dispatch("/api/v1/hazards/flood", "lat=29.4&lon=-98.5")
        self.assertEqual(status, 200)
        provider.assert_called_once_with("flood", 29.4, -98.5, "BC")
        self.assertIsNone(payload["data"]["points"][-1]["severity"])
        self.assertEqual(payload["data"]["source_name"], "Test model")
        self.assertEqual(payload["meta"]["request"]["site_class"], "BC")
        self.assert_contract(payload, "/api/v1/hazards/{peril}")

    def test_auto_reuses_map_selection(self):
        chosen = {**curve("rainfall"), "selection": {"explanation": "County context"}}
        with patch("hazard_relevance.most_relevant", return_value=chosen) as provider:
            status, payload = dispatch("/api/v1/hazards/auto", "lat=29&lon=-98&site_class=D")
        self.assertEqual(status, 200)
        provider.assert_called_once_with(29, -98, "D")
        self.assertEqual(payload["data"]["selection"], chosen["selection"])
        self.assertEqual(payload["meta"]["request"]["peril"], "auto")

    def test_comparison_matches_map_and_keeps_ranges_and_zeros(self):
        source = curve("cyclone")
        source["points"] += [{"severity": 3, "frequency_pct": 2}, {"severity": 5, "frequency_pct": 0}]
        with patch("api_v1.disaster_at", return_value=source):
            status, payload = dispatch("/api/v1/trigger-comparisons/cyclone", "lat=29&lon=-98&payout_usd=50000")
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual([row["severity"] for row in data["comparisons"]], [1, 3, 5])
        self.assertEqual(data["comparisons"][1]["frequency_pct"], {"minimum": 1, "maximum": 2})
        self.assertEqual(data["comparisons"][1]["expected_annual_contribution_usd"], {"minimum": 500, "maximum": 1000})
        self.assertEqual(data["comparisons"][2]["expected_annual_contribution_usd"]["maximum"], 0)
        self.assertEqual(data["frequency_basis"], "historical_annual_frequency")
        self.assert_contract(payload, "/api/v1/trigger-comparisons/{peril}")
        zero = comparison(source, Decimal("0"))
        self.assertTrue(all(row["expected_annual_contribution_usd"] == {"minimum": 0, "maximum": 0} for row in zero["comparisons"]))

    def test_custom_threshold_interpolates_extrapolates_and_validates(self):
        source = curve("earthquake")  # levels 1 -> 10%, 3 -> 1%
        with patch("api_v1.disaster_at", return_value=source):
            status, payload = dispatch("/api/v1/trigger-comparisons/earthquake", "lat=29&lon=-98&payout_usd=50000&threshold=2")
        self.assertEqual(status, 200)
        custom = payload["data"]["custom_trigger"]
        self.assertEqual(custom["method"], "interpolated")
        self.assertAlmostEqual(custom["frequency_pct"]["minimum"], 10 ** 0.5)
        self.assertEqual(custom["expected_annual_contribution_usd"]["minimum"], 1581.14)
        self.assertEqual(custom["basis_severities"], [1, 3])
        self.assertEqual([row["severity"] for row in payload["data"]["comparisons"]], [1, 3], "rows stay source-only")
        self.assertEqual(payload["meta"]["request"]["threshold"], 2)
        self.assert_contract(payload, "/api/v1/trigger-comparisons/{peril}")
        with patch("api_v1.disaster_at", return_value=source):
            _, payload = dispatch("/api/v1/trigger-comparisons/earthquake", "lat=29&lon=-98&payout_usd=50000&threshold=7")
        custom = payload["data"]["custom_trigger"]
        self.assertEqual((custom["method"], custom["direction"]), ("extrapolated", "above"))
        self.assertAlmostEqual(custom["frequency_pct"]["minimum"], 0.01)
        self.assertEqual(custom["reach_segment_widths"], 2)
        self.assertIn("highly uncertain", custom["note"])
        self.assert_contract(payload, "/api/v1/trigger-comparisons/{peril}")
        with patch("api_v1.disaster_at", return_value=source):
            _, payload = dispatch("/api/v1/trigger-comparisons/earthquake", "lat=29&lon=-98&payout_usd=50000&threshold=3")
        self.assertEqual((payload["data"]["custom_trigger"]["method"], payload["data"]["custom_trigger"]["estimate"]), ("source", False))
        with patch("api_v1.disaster_at", return_value=source):
            _, payload = dispatch("/api/v1/trigger-comparisons/earthquake", "lat=29&lon=-98&payout_usd=50000")
        self.assertNotIn("custom_trigger", payload["data"])
        missing = {"peril": "flood", "status": "unavailable", "points": [], "reason": "No installed tile"}
        with patch("api_v1.disaster_at", return_value=missing):
            status, payload = dispatch("/api/v1/trigger-comparisons/flood", "lat=0&lon=0&payout_usd=1&threshold=1")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["custom_trigger"]["status"], "unavailable")
        self.assert_contract(payload, "/api/v1/trigger-comparisons/{peril}")
        with patch("api_v1.disaster_at") as provider:
            for bad in ["-1", "nan", "abc", "inf"]:
                self.assertEqual(dispatch("/api/v1/trigger-comparisons/flood", f"lat=0&lon=0&payout_usd=1&threshold={bad}")[0], 400, bad)
            self.assertEqual(dispatch("/api/v1/hazards/flood", "lat=0&lon=0&threshold=1")[0], 400, "threshold is for comparisons only")
        provider.assert_not_called()

    def test_custom_threshold_matches_map_javascript(self):
        import shutil, subprocess
        from custom_trigger import custom_trigger_level
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        cases = [
            ([[1, 10, 10], [2, 1, 1], [4, .1, .1]], [0, .5, 1.5, 2, 3, 6, 10]),
            ([[1, 4, 16], [3, 1, 1]], [0, 2, 5]),
            ([[1, 2, 2], [3, 0, 0]], [0.5, 2, 5]),
            ([[1, 5, 5], [2, 5, 5]], [0, 3]),
            ([[1, 5, 5]], [1, 3]),
            # Nearly equal depths with very different odds: no overflow, floor applies far above.
            ([[14.44, 20, 20], [14.47, .2, .2]], [1, 30]),
            # Observed-record (wildfire) curves: bounded past the data.
            ([[0.1, 9.09, 9.09], [0.3, 6.06, 6.06], [1, 6.06, 6.06], [3, 3.03, 3.03]], [0.05, 2, 3, 100], False),
            ([[1, 5, 5]], [1, 3], False),
        ]
        script = ("const {hazardCustomTriggerLevel: f} = require('./hazard_trigger.js');"
                  "const cases = JSON.parse(process.argv[1]);"
                  "console.log(JSON.stringify(cases.map(([levels, xs, extrapolate = true]) => xs.map(x => f(levels.map(([severity, minimum, maximum]) => ({severity, minimum, maximum})), x, {extrapolate})))))")
        js = json.loads(subprocess.run(["node", "-e", script, json.dumps(cases)], capture_output=True, text=True, check=True,
                                       cwd=Path(__file__).resolve().parents[1]).stdout)
        for case, js_results in zip(cases, js):
            levels, xs, extrapolate = (*case, True)[:3]
            levels = [{"severity": a, "minimum": b, "maximum": c} for a, b, c in levels]
            for x, expected in zip(xs, js_results):
                with self.subTest(levels=levels, threshold=x, extrapolate=extrapolate):
                    actual = custom_trigger_level(levels, x, extrapolate)
                    self.assertEqual("error" in actual, "error" in expected)
                    if "error" in actual:
                        continue
                    self.assertEqual(actual["method"], expected["method"])
                    self.assertEqual(actual["bound"], expected.get("bound"))
                    self.assertAlmostEqual(actual["minimum"], expected["minimum"], places=12)
                    self.assertAlmostEqual(actual["maximum"], expected["maximum"], places=12)
                    self.assertEqual(bool(actual.get("floored")), bool(expected.get("floored")))

    def test_contributions_round_half_up_and_omit_invalid_source_values(self):
        source = curve("wildfire")
        source["points"] = [{"severity": 1, "frequency_pct": .005}, {"severity": True, "frequency_pct": 1},
                            {"severity": 2, "frequency_pct": float("nan")}, {"severity": 3, "frequency_pct": 101}]
        result = comparison(source, Decimal("100"))
        self.assertEqual(len(result["comparisons"]), 1)
        self.assertEqual(result["comparisons"][0]["expected_annual_contribution_usd"]["minimum"], .01)
        self.assertEqual(result["frequency_basis"], "historical_annual_frequency")

    def fire_proximity_fixture(self):
        # 33 baseline years: ten 50-acre fires at 3 km, five 500-acre fires at 8 km, two 2,000-acre fires at 15 km.
        rows = ([[year, 3.0, 50] for year in range(1992, 2002)] + [[year, 8.0, 500] for year in range(2002, 2007)]
                + [[year, 15.0, 2000] for year in (2007, 2008)])
        return {"status": "available", "source_name": "USFS FPA FOD", "source_url": "https://example.org/fpa",
                "baseline": {"start_year": 1992, "end_year": 2024, "year_count": 33},
                "size_exceedance": {"sized_fires": {"fields": ["year", "distance_km", "reported_acres"],
                                                    "max_distance_km": 20, "rows": rows}}}

    def test_wildfire_uses_nearby_fire_sizes_and_observed_years(self):
        share = lambda years: years / 33 * 100
        with patch("api_v1.fire_proximity", return_value=self.fire_proximity_fixture()) as provider,              patch("api_v1.disaster_at") as old_model:
            status, payload = dispatch("/api/v1/hazards/wildfire", "lat=30.6&lon=-96.3")
            self.assertEqual(status, 200)
            data = payload["data"]
            self.assertEqual((data["peril"], data["unit"], data["radius_km"]), ("wildfire", "acres", 10))
            # Sizes never observed within the radius are left out rather than priced at 0%.
            expected = [(acres, share(15)) for acres in (0.1, 0.3, 1, 3, 10, 30)] + [(100, share(5)), (300, share(5))]
            self.assertEqual([(p["severity"], p["frequency_pct"]) for p in data["points"]], expected)
            self.assertEqual(data["record_period"], {"start_year": 1992, "end_year": 2024, "years": 33})
            self.assert_contract(payload, "/api/v1/hazards/{peril}")
            # Any distance up to 20 km is computed from the records, not interpolated between radii.
            status, between = dispatch("/api/v1/hazards/wildfire", "lat=30.6&lon=-96.3&radius_km=7.5")
            self.assertEqual((status, between["data"]["radius_km"]), (200, 7.5))
            self.assertEqual([(p["severity"], p["frequency_pct"]) for p in between["data"]["points"]][-1], (30, share(10)))
            self.assertIn("within 7.5 km", between["data"]["metric"])
            self.assert_contract(between, "/api/v1/hazards/{peril}")
            status, compared = dispatch("/api/v1/trigger-comparisons/wildfire", "lat=30.6&lon=-96.3&radius_km=20&payout_usd=10000")
            self.assertEqual(status, 200)
            self.assertEqual(compared["data"]["frequency_basis"], "historical_annual_frequency")
            self.assertEqual(compared["data"]["comparisons"][-1]["severity"], 1000)
            self.assertAlmostEqual(compared["data"]["comparisons"][-1]["expected_annual_contribution_usd"]["minimum"], 606.06)
            self.assertIn("observed share of archive years", compared["data"]["assumptions"][-1])
            self.assert_contract(compared, "/api/v1/trigger-comparisons/{peril}")
            status, area = dispatch("/api/v1/areas/wildfire", "south=30&west=-97&north=31&east=-96&radius_km=5")
            self.assertEqual(status, 200)
            self.assertEqual(area["data"]["radius_km"], 5)
            self.assertIn("center (30.50000, -96.50000)", area["data"]["notes"][0])
            self.assert_contract(area, "/api/v1/areas/{peril}")
        provider.assert_called_with(30.5, -96.5)
        old_model.assert_not_called()

    def test_wildfire_custom_threshold_is_bounded_not_extrapolated(self):
        with patch("api_v1.fire_proximity", return_value=self.fire_proximity_fixture()):
            status, payload = dispatch("/api/v1/trigger-comparisons/wildfire",
                                       "lat=30.6&lon=-96.3&radius_km=10&payout_usd=10000&threshold=5000")
            custom = payload["data"]["custom_trigger"]
            self.assertEqual((status, custom["method"], custom["bound"], custom["direction"]), (200, "bounded", "upper", "above"))
            self.assertEqual(custom["basis_severities"], [300])
            self.assertAlmostEqual(custom["frequency_pct"]["maximum"], 5 / 33 * 100)
            self.assertIn("upper bound", custom["note"])
            self.assertTrue(any("never extrapolated" in text for text in payload["data"]["assumptions"]))
            self.assert_contract(payload, "/api/v1/trigger-comparisons/{peril}")
            status, inside = dispatch("/api/v1/trigger-comparisons/wildfire",
                                      "lat=30.6&lon=-96.3&radius_km=10&payout_usd=10000&threshold=50")
            self.assertEqual(inside["data"]["custom_trigger"]["method"], "interpolated")
        with patch("api_v1.disaster_at", return_value=curve("flood")):
            status, flood = dispatch("/api/v1/trigger-comparisons/flood", "lat=30&lon=-97&payout_usd=1&threshold=99")
        self.assertNotEqual(flood["data"]["custom_trigger"].get("method"), "bounded", "other hazards keep their tail rule")

    def test_wildfire_without_reported_fires_is_unavailable_not_zero(self):
        with patch("api_v1.fire_proximity", return_value=self.fire_proximity_fixture()):
            status, payload = dispatch("/api/v1/trigger-comparisons/wildfire", "lat=30.6&lon=-96.3&radius_km=2&payout_usd=10000")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["status"], "unavailable")
        self.assertEqual(payload["data"]["comparisons"], [])
        self.assertIn("does not mean zero future risk", payload["data"]["reason"])

    def test_old_fire_models_and_bad_radius_are_rejected(self):
        with patch("api_v1.fire_proximity") as provider, patch("api_v1.disaster_at") as old_model:
            for path, query in [("/api/v1/hazards/fireline_intensity", "lat=30&lon=-97"),
                                ("/api/v1/hazards/potential_fire_intensity", "lat=30&lon=-97"),
                                ("/api/v1/trigger-comparisons/fireline_intensity", "lat=30&lon=-97&payout_usd=1"),
                                ("/api/v1/areas/potential_fire_intensity", "south=30&west=-97&north=31&east=-96"),
                                ("/api/v1/monitoring-stations", "peril=fireline_intensity&lat=30&lon=-97"),
                                ("/api/v1/hazards/wildfire", "lat=30&lon=-97&radius_km=0"),
                                ("/api/v1/hazards/wildfire", "lat=30&lon=-97&radius_km=20.5"),
                                ("/api/v1/hazards/wildfire", "lat=30&lon=-97&radius_km=nan"),
                                ("/api/v1/hazards/wildfire", "lat=30&lon=-97&radius_km=inf"),
                                ("/api/v1/hazards/flood", "lat=30&lon=-97&radius_km=10")]:
                with self.subTest(path=path, query=query):
                    status, payload = dispatch(path, query)
                    self.assertEqual(status, 400)
                    self.assertEqual(payload["error"]["code"], "invalid_request")
        provider.assert_not_called()
        old_model.assert_not_called()
        spec = json.dumps(openapi_document())
        for removed in ("fireline_intensity", "potential_fire_intensity"):
            self.assertNotIn(removed, spec)

    def test_invalid_inputs_fail_before_any_provider_call(self):
        bad_queries = ["", "lat=nan&lon=0", "lat=91&lon=0", "lat=0&lon=181", "lat=0&lon=inf",
                       "lat=0&lat=1&lon=0", "lat=&lon=0", "lat=0&lon=0&site_class=Z", "lat=0&lon=0&typo=1"]
        with patch("api_v1.disaster_at") as provider:
            for query in bad_queries:
                with self.subTest(query=query):
                    status, payload = dispatch("/api/v1/hazards/flood", query)
                    self.assertEqual(status, 400)
                    self.assertEqual(payload["error"]["code"], "invalid_request")
                    self.assert_contract(payload, "/api/v1/hazards/{peril}", 400)
            for payout in ["", "-1", "nan", "inf", "1.001", "1000000000000.01", "abc"]:
                status, _ = dispatch("/api/v1/trigger-comparisons/flood", f"lat=0&lon=0&payout_usd={payout}")
                self.assertEqual(status, 400, payout)
            self.assertEqual(dispatch("/api/v1/hazards/hurricane", "lat=0&lon=0")[0], 400)
            self.assertEqual(dispatch("/api/v1/health", "&".join(f"x{i}=1" for i in range(21)))[0], 400)
        provider.assert_not_called()

    def test_unavailable_is_distinct_from_failure(self):
        missing = {"peril": "flood", "status": "unavailable", "points": [], "reason": "No installed tile"}
        with patch("api_v1.disaster_at", return_value=missing):
            status, payload = dispatch("/api/v1/trigger-comparisons/flood", "lat=0&lon=0&payout_usd=50000")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "unavailable")
        self.assertEqual(payload["data"]["comparisons"], [])
        self.assert_contract(payload, "/api/v1/trigger-comparisons/{peril}")
        with patch("api_v1.disaster_at", side_effect=OSError("private upstream diagnostic")):
            status, payload = dispatch("/api/v1/hazards/flood", "lat=0&lon=0")
        self.assertEqual(status, 502)
        self.assertIsNone(payload["data"])
        self.assertNotIn("private upstream diagnostic", json.dumps(payload))
        self.assert_contract(payload, "/api/v1/hazards/{peril}", 502)
        # Truncated or malformed upstream bodies are provider failures too, not crashes.
        import http.client
        for error in (http.client.IncompleteRead(b"{"), AttributeError("'list' object has no attribute 'get'"),
                      IndexError("list index out of range")):
            with self.subTest(error=type(error).__name__), patch("api_v1.disaster_at", side_effect=error):
                status, payload = dispatch("/api/v1/hazards/flood", "lat=0&lon=0")
            self.assertEqual(status, 502)
            self.assert_contract(payload, "/api/v1/hazards/{peril}", 502)

    def test_area_contract_with_real_aggregation_and_partial_coverage(self):
        with patch("area_hazard.disaster_at", return_value=curve()):
            status, payload = dispatch("/api/v1/areas/flood", "south=29&west=-99&north=30&east=-98")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["area"]["sample_count"], 25)
        self.assertEqual(payload["data"]["points"][0]["evaluated_samples"], 25)
        self.assert_contract(payload, "/api/v1/areas/{peril}")
        with patch("api_v1.area_disaster") as provider:
            self.assertEqual(dispatch("/api/v1/areas/flood", "south=30&west=-99&north=29&east=-98")[0], 400)
            provider.assert_not_called()

    def test_stations_not_found_and_validation(self):
        source = {"peril": "earthquake", "status": "not_found", "station": None,
                  "network": "Test network", "search_radius_km": 200, "message": "No station"}
        with patch("api_v1.nearest_station", return_value=source) as provider:
            status, payload = dispatch("/api/v1/monitoring-stations", "peril=earthquake&lat=29&lon=-98")
        self.assertEqual(status, 200)
        provider.assert_called_once_with("earthquake", 29, -98)
        self.assertEqual(payload["status"], "not_found")
        self.assert_contract(payload, "/api/v1/monitoring-stations")
        self.assertEqual(dispatch("/api/v1/monitoring-stations", "peril=auto&lat=0&lon=0")[0], 400)

    def test_http_routes_headers_docs_spec_and_methods(self):
        for path, expected in [("/api/v1/health", 200), ("/api/v1/nothing", 404),
                               ("/api/v1/hazards/flood?lat=NaN&lon=0", 400)]:
            status, headers, body = http_request(path)
            self.assertEqual(status, expected)
            self.assertIn("application/json", headers)
            self.assertIn("no-store", headers)
            self.assertIn("api_version", json.loads(body))
        status, _, body = http_request("/api/v1/openapi.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["openapi"], "3.1.0")
        for method in ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]:
            status, headers, body = http_request("/api/v1/health", method)
            self.assertEqual(status, 405)
            self.assertIn("Allow: GET", headers)
            if method != "HEAD":
                self.assertEqual(json.loads(body)["error"]["code"], "method_not_allowed")
            else:
                self.assertEqual(body, b"")
        status, _, body = http_request("/api/docs")
        self.assertEqual(status, 200)
        self.assertIn(b"Try a request", body)
        status, _, body = http_request("/docs/api-explorer.js")
        self.assertEqual(status, 200)
        self.assertIn(b"openapi.json", body)

    def test_legacy_map_endpoint_unchanged(self):
        with patch("disaster_data.disaster_at", return_value=curve()):
            status, _, body = http_request("/api/disaster?peril=flood&lat=29&lon=-98")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), curve())

    def test_python_client_exports_and_skips_missing_data(self):
        result = dispatch("/api/v1/health", "")[1]
        result["meta"]["request"] = {"peril": "flood", "lat": 29.4, "lon": -98.5, "site_class": "BC"}
        result["data"] = comparison(curve(), Decimal("50000"))
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            output = Path(directory) / "comparison.json"
            csv_file = Path(directory) / "comparison.csv"
            with patch("examples.api_client.fetch_comparison", return_value=result), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--output", str(output), "--csv", str(csv_file)]), 0)
            self.assertEqual(json.loads(output.read_text())["data"]["payout_usd"], 50000)
            self.assertIn("modeled_annual_probability", csv_file.read_text())
            csv_file.unlink()
            result.update(status="unavailable", data={"reason": "Missing model"})
            with patch("examples.api_client.fetch_comparison", return_value=result), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--csv", str(csv_file)]), 0)
            self.assertFalse(csv_file.exists())

    def address_match(self):
        return {"status": "matched", "normalized_address": "100 Dolorosa St, San Antonio, TX",
                "matched_address": "100 DOLOROSA, SAN ANTONIO, TX, 78205", "latitude": 29.424206, "longitude": -98.493261,
                "source_name": "US Census Geocoding Services", "source_url": "https://geocoding.geo.census.gov/",
                "approximate": True, "note": "Approximate address point; verify the match."}

    def test_address_inputs_resolve_for_every_point_route(self):
        for route in ["hazards/flood", "trigger-comparisons/flood", "monitoring-stations"]:
            query = {"address": "100   Dolorosa St , San Antonio, TX"}
            if route.startswith("trigger"):
                query["payout_usd"] = "50000"
            if route == "monitoring-stations":
                query["peril"] = "flood"
            with patch("api_v1.geocode_address", return_value=self.address_match()), \
                    patch("api_v1.disaster_at", return_value=curve()) as hazard, \
                    patch("api_v1.nearest_station", return_value={"status": "not_found"}) as station:
                status, payload = dispatch("/api/v1/" + route, urlencode(query))
            self.assertEqual(status, 200)
            self.assertEqual(payload["meta"]["location"]["matched_address"], self.address_match()["matched_address"])
            self.assertEqual(payload["meta"]["request"]["lat"], 29.424206)
            if route != "monitoring-stations":
                hazard.assert_called_once_with("flood", 29.424206, -98.493261, "BC")
                contract = "/api/v1/trigger-comparisons/{peril}" if route.startswith("trigger") else "/api/v1/hazards/{peril}"
                self.assert_contract(payload, contract)
            else:
                station.assert_called_once_with("flood", 29.424206, -98.493261)

    def test_address_failures_never_compute_hazard(self):
        for outcome, code in [("no_match", "address_not_found"), ("ambiguous", "address_ambiguous")]:
            lookup = {**self.address_match(), "status": outcome, "message": "Check the address", "candidates": []}
            with patch("api_v1.geocode_address", return_value=lookup), patch("api_v1.disaster_at") as provider:
                status, payload = dispatch("/api/v1/trigger-comparisons/flood", "address=wrong&payout_usd=50000")
            self.assertEqual(status, 422)
            self.assertEqual(payload["error"]["code"], code)
            self.assertIsNone(payload["data"])
            provider.assert_not_called()
            self.assert_contract(payload, "/api/v1/trigger-comparisons/{peril}", 422)
        with patch("api_v1.geocode_address", side_effect=OSError("offline")), patch("api_v1.disaster_at") as provider:
            status, payload = dispatch("/api/v1/hazards/flood", "address=100+Dolorosa+St")
        self.assertEqual(status, 502)
        provider.assert_not_called()

    def test_address_and_coordinates_are_mutually_exclusive(self):
        with patch("api_v1.geocode_address") as geocoder, patch("api_v1.disaster_at") as provider:
            for query in ["address=100+Dolorosa&lat=29&lon=-98", "address=100+Dolorosa&lat=29", "lat=29",
                          "address=+++", "address=" + "a" * 101, "address=x&site_class=INVALID"]:
                self.assertEqual(dispatch("/api/v1/hazards/flood", query)[0], 400, query)
            self.assertEqual(dispatch("/api/v1/trigger-comparisons/flood", "address=x&payout_usd=-1")[0], 400)
            geocoder.assert_not_called()
            provider.assert_not_called()

    def test_geocode_endpoint_reports_match_outcomes(self):
        for outcome in ["matched", "no_match", "ambiguous"]:
            with patch("api_v1.geocode_address", return_value={**self.address_match(), "status": outcome}):
                status, payload = dispatch("/api/v1/geocode", "address=100+++Dolorosa+St%2C+San+Antonio%2C+TX")
            self.assertEqual(status, 200)
            self.assertEqual(payload["data"]["match_status"], outcome)
            self.assertEqual(payload["status"], "available" if outcome == "matched" else "unavailable")
            self.assert_contract(payload, "/api/v1/geocode")

    def test_address_client_exports_resolved_coordinates_and_prints_match(self):
        with patch("api_v1.geocode_address", return_value=self.address_match()), patch("api_v1.disaster_at", return_value=curve()):
            _, result = dispatch("/api/v1/trigger-comparisons/flood", "address=100+Dolorosa+St&payout_usd=50000")
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            csv_path = Path(directory) / "address.csv"
            output = io.StringIO()
            with patch("examples.api_client.fetch_comparison", return_value=result) as fetch, contextlib.redirect_stdout(output):
                self.assertEqual(main(["--address", "100 Dolorosa St", "--csv", str(csv_path)]), 0)
            self.assertEqual(fetch.call_args.kwargs["address"], "100 Dolorosa St")
            self.assertIn("100 DOLOROSA, SAN ANTONIO", output.getvalue())
            self.assertIn("29.424206,-98.493261", csv_path.read_text())
            self.assertIn("matched_address", csv_path.read_text())
        for args in [["--address", "x", "--lat", "29", "--lon", "-98"], ["--lat", "29"], ["--address", " "]]:
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                main(args)


if __name__ == "__main__":
    unittest.main()
