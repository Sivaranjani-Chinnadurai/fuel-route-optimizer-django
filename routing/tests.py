"""Unit and integration tests for fuel route optimization, geocoding, CSV loading, and API."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from routing.models import FuelStation
from routing.services.geocoder import (
    LocationOutsideUSAError,
    geocode_us_location,
)
from routing.services.optimizer import (
    ProjectedStation,
    UnreachableRouteError,
    optimize_fuel_stops,
    project_stations_onto_route,
)
from routing.services.osrm import RouteNotFoundError, encode_polyline, fetch_driving_route
from routing.services.station_index import (
    StationRecord,
    StationSpatialIndex,
    invalidate_station_index,
    set_station_index_for_tests,
)
from routing.services.us_places import (
    USPlaceIndex,
    compact_city_name,
    normalize_city_name,
    set_us_place_index_for_tests,
)


def _make_station(
    opis_id: int,
    price: float,
    lat: float = 40.0,
    lon: float = -90.0,
    city: str = "TestCity",
    state: str = "IL",
) -> StationRecord:
    return StationRecord(
        opis_id=opis_id,
        name=f"Station #{opis_id}",
        address="I-80, EXIT 1",
        city=city,
        state=state,
        retail_price=price,
        latitude=lat,
        longitude=lon,
    )


class OptimizerAlgorithmTests(TestCase):
    """Tests for the Khuller-Malekian-Mestre minimum-cost refueling algorithm and projection."""

    def test_short_route_with_full_tank_requires_zero_stops(self) -> None:
        stations = [
            ProjectedStation(_make_station(1, 3.00), mile_marker=100.0, distance_from_route_miles=1.0),
            ProjectedStation(_make_station(2, 2.80), mile_marker=220.0, distance_from_route_miles=2.0),
        ]
        res = optimize_fuel_stops(
            stations,
            total_distance_miles=300.0,
            max_range_miles=500.0,
            mpg=10.0,
            initial_tank_gallons=50.0,
        )
        self.assertEqual(res.fuel_stops, [])
        self.assertEqual(res.total_gallons_consumed, 30.0)
        self.assertEqual(res.total_gallons_purchased_at_stops, 0.0)
        self.assertEqual(res.total_fuel_cost_at_stops, 0.0)
        # Neither station is within 75 miles of start, so reference price falls back to cheapest on route ($2.80/gal)
        self.assertAlmostEqual(res.total_trip_fuel_cost, 84.0, places=2)

    def test_short_route_with_station_near_start_uses_start_reference_price(self) -> None:
        stations = [
            ProjectedStation(_make_station(1, 3.00), mile_marker=50.0, distance_from_route_miles=1.0),
            ProjectedStation(_make_station(2, 2.80), mile_marker=220.0, distance_from_route_miles=2.0),
        ]
        res = optimize_fuel_stops(
            stations,
            total_distance_miles=300.0,
            max_range_miles=500.0,
            mpg=10.0,
            initial_tank_gallons=50.0,
        )
        self.assertEqual(res.fuel_stops, [])
        self.assertAlmostEqual(res.total_trip_fuel_cost, 90.0, places=2)

    def test_short_route_with_empty_tank_buys_at_cheapest_station(self) -> None:
        stations = [
            ProjectedStation(_make_station(1, 3.50), mile_marker=5.0, distance_from_route_miles=0.5),
            ProjectedStation(_make_station(2, 2.80), mile_marker=100.0, distance_from_route_miles=1.0),
        ]
        res = optimize_fuel_stops(
            stations,
            total_distance_miles=300.0,
            max_range_miles=500.0,
            mpg=10.0,
            initial_tank_gallons=0.0,
        )
        # Should buy just enough at $3.50 to reach mile 100 (9.5 gal), then 20.0 gal at $2.80
        self.assertEqual(len(res.fuel_stops), 2)
        self.assertEqual(res.fuel_stops[0].station.opis_id, 1)
        self.assertAlmostEqual(res.fuel_stops[0].gallons_purchased, 9.5, places=2)
        self.assertEqual(res.fuel_stops[1].station.opis_id, 2)
        self.assertAlmostEqual(res.fuel_stops[1].gallons_purchased, 20.0, places=2)
        self.assertAlmostEqual(res.total_gallons_purchased_at_stops, 29.5, places=2)

    def test_partial_fill_to_reach_cheaper_station_ahead(self) -> None:
        # Start full (500 mi). Station A at 100 ($2.80), B at 450 ($2.85), C at 650 ($2.50), End 700.
        # Pure fuel-cost optimum (stop_penalty=0): fill at A (10 gal), buy 5 gal @ B to hit C empty, buy 5 gal @ C.
        stations = [
            ProjectedStation(_make_station(1, 2.80), mile_marker=100.0, distance_from_route_miles=0.5),
            ProjectedStation(_make_station(2, 2.85), mile_marker=450.0, distance_from_route_miles=0.5),
            ProjectedStation(_make_station(3, 2.50), mile_marker=650.0, distance_from_route_miles=0.5),
        ]
        res = optimize_fuel_stops(
            stations,
            total_distance_miles=700.0,
            max_range_miles=500.0,
            mpg=10.0,
            initial_tank_gallons=50.0,
            stop_penalty_usd=0.0,
        )
        self.assertEqual([s.station.opis_id for s in res.fuel_stops], [1, 2, 3])
        self.assertAlmostEqual(res.fuel_stops[0].gallons_purchased, 10.0, places=2)
        self.assertAlmostEqual(res.fuel_stops[1].gallons_purchased, 5.0, places=2)
        self.assertAlmostEqual(res.fuel_stops[2].gallons_purchased, 5.0, places=2)
        self.assertAlmostEqual(res.total_gallons_purchased_at_stops, 20.0, places=2)
        self.assertAlmostEqual(res.total_fuel_cost_at_stops, 54.75, places=2)

    def test_stop_penalty_avoids_micro_topups_on_rising_prices(self) -> None:
        # Rising prices after mile 400: 400 ($2.80), 420 ($2.90), 440 ($2.95), 800 ($3.10), End 1100.
        # Should fill at 400 and skip micro-top-ups at 420 & 440, jumping straight to 800.
        stations = [
            ProjectedStation(_make_station(1, 2.80), mile_marker=400.0, distance_from_route_miles=0.5),
            ProjectedStation(_make_station(2, 2.90), mile_marker=420.0, distance_from_route_miles=0.5),
            ProjectedStation(_make_station(3, 2.95), mile_marker=440.0, distance_from_route_miles=0.5),
            ProjectedStation(_make_station(4, 3.10), mile_marker=800.0, distance_from_route_miles=0.5),
        ]
        res = optimize_fuel_stops(
            stations,
            total_distance_miles=1100.0,
            max_range_miles=500.0,
            mpg=10.0,
            initial_tank_gallons=50.0,
            stop_penalty_usd=3.0,
        )
        self.assertEqual([s.station.opis_id for s in res.fuel_stops], [1, 4])
        self.assertAlmostEqual(res.fuel_stops[0].gallons_purchased, 40.0, places=2)
        self.assertAlmostEqual(res.fuel_stops[1].gallons_purchased, 20.0, places=2)
        self.assertAlmostEqual(res.total_gallons_purchased_at_stops, 60.0, places=2)

    def test_skips_expensive_station_when_cheaper_is_reachable_on_initial_tank(self) -> None:
        stations = [
            ProjectedStation(_make_station(1, 3.80), mile_marker=100.0, distance_from_route_miles=0.5),
            ProjectedStation(_make_station(2, 2.90), mile_marker=400.0, distance_from_route_miles=0.5),
        ]
        res = optimize_fuel_stops(
            stations,
            total_distance_miles=750.0,
            max_range_miles=500.0,
            mpg=10.0,
            initial_tank_gallons=50.0,
        )
        self.assertEqual(len(res.fuel_stops), 1)
        self.assertEqual(res.fuel_stops[0].station.opis_id, 2)
        self.assertAlmostEqual(res.fuel_stops[0].gallons_purchased, 25.0, places=2)
        self.assertAlmostEqual(res.total_fuel_cost_at_stops, 72.50, places=2)

    def test_unreachable_gap_raises_error(self) -> None:
        stations = [
            ProjectedStation(_make_station(1, 3.00), mile_marker=100.0, distance_from_route_miles=1.0),
        ]
        with self.assertRaises(UnreachableRouteError):
            optimize_fuel_stops(
                stations,
                total_distance_miles=800.0,
                max_range_miles=500.0,
                mpg=10.0,
                initial_tank_gallons=50.0,
            )

    def test_corridor_projection_widens_for_sparse_gap(self) -> None:
        # Straight east-west route along lat=40.0 from lon=-95.0 to lon=-83.0 (~636 miles)
        coords = [[-95.0, 40.0], [-89.0, 40.0], [-83.0, 40.0]]
        # Station at ~28 miles off route near midpoint (lon=-89.0, lat=40.40)
        off_route_station = _make_station(99, 3.10, lat=40.40, lon=-89.0)
        idx = StationSpatialIndex([off_route_station])

        projected, effective_corridor = project_stations_onto_route(
            coords,
            total_distance_miles=636.0,
            corridor_miles=15.0,
            max_range_miles=500.0,
            station_index=idx,
        )
        self.assertEqual(len(projected), 1)
        self.assertEqual(projected[0].station.opis_id, 99)
        self.assertGreater(effective_corridor, 15.0)


class GeocodingTests(TestCase):
    """Tests for offline US city/ZIP lookup, coordinate validation, and US boundary checks."""

    def setUp(self) -> None:
        cache.clear()
        self.test_index = USPlaceIndex(
            city_coords={
                ("new york", "NY"): (40.7128, -74.0060),
                ("saint louis", "MO"): (38.6270, -90.1994),
                ("chicago", "IL"): (41.8781, -87.6298),
            },
            compact_coords={
                ("newyork", "NY"): (40.7128, -74.0060),
                ("saintlouis", "MO"): (38.6270, -90.1994),
                ("mccalla", "AL"): (33.3471, -87.0156),
            },
            zip_coords={
                "90210": (34.0901, -118.4065, "Beverly Hills", "CA"),
            },
        )
        set_us_place_index_for_tests(self.test_index)

    def tearDown(self) -> None:
        set_us_place_index_for_tests(None)
        cache.clear()

    def test_city_normalization_helpers(self) -> None:
        self.assertEqual(normalize_city_name("St. Louis"), "saint louis")
        self.assertEqual(compact_city_name("Mc Calla"), "mccalla")

    def test_local_city_state_lookup_uses_zero_external_calls(self) -> None:
        loc = geocode_us_location("St. Louis, Missouri")
        self.assertAlmostEqual(loc.latitude, 38.6270, places=3)
        self.assertEqual(loc.external_calls_made, 0)
        self.assertEqual(loc.source, "local_city_index")

    def test_local_zip_lookup_uses_zero_external_calls(self) -> None:
        loc = geocode_us_location("90210")
        self.assertAlmostEqual(loc.latitude, 34.0901, places=3)
        self.assertEqual(loc.external_calls_made, 0)
        self.assertEqual(loc.source, "local_zip_index")

    def test_outside_us_coordinates_rejected(self) -> None:
        with self.assertRaises(LocationOutsideUSAError):
            geocode_us_location("48.8566,2.3522")

    @patch("routing.services.geocoder.requests.get")
    def test_outside_us_remote_result_rejected(self, mock_get: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "features": [
                {
                    "geometry": {"coordinates": [-79.3832, 43.6532]},
                    "properties": {"name": "Toronto", "countrycode": "CA", "country": "Canada"},
                }
            ]
        }
        mock_get.return_value = mock_resp

        with self.assertRaises(LocationOutsideUSAError):
            geocode_us_location("Toronto, Canada")


class OSRMClientTests(TestCase):
    """Tests for OSRM route client caching and polyline encoding."""

    def setUp(self) -> None:
        cache.clear()

    def tearDown(self) -> None:
        cache.clear()

    def test_encode_polyline(self) -> None:
        encoded = encode_polyline([[-120.2, 38.5], [-120.95, 40.7], [-126.453, 43.252]])
        self.assertEqual(encoded, "_p~iF~ps|U_ulLnnqC_mqNvxq`@")

    @patch("routing.services.osrm.requests.get")
    def test_fetch_driving_route_caches_single_call(self, mock_get: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "code": "Ok",
            "routes": [
                {
                    "distance": 160934.4,  # 100 miles
                    "duration": 5400.0,    # 90 minutes
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[-87.6298, 41.8781], [-89.6501, 39.7817]],
                    },
                }
            ],
        }
        mock_get.return_value = mock_resp

        first = fetch_driving_route(41.8781, -87.6298, 39.7817, -89.6501)
        self.assertAlmostEqual(first.distance_miles, 100.0, places=2)
        self.assertEqual(first.external_calls_made, 1)
        self.assertEqual(mock_get.call_count, 1)

        second = fetch_driving_route(41.8781, -87.6298, 39.7817, -89.6501)
        self.assertAlmostEqual(second.distance_miles, 100.0, places=2)
        self.assertEqual(second.external_calls_made, 0)
        self.assertEqual(mock_get.call_count, 1)

    @patch("routing.services.osrm.requests.get")
    def test_fetch_driving_route_no_route_raises(self, mock_get: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"code": "NoRoute", "message": "Impossible route"}
        mock_get.return_value = mock_resp

        with self.assertRaises(RouteNotFoundError):
            fetch_driving_route(41.8781, -87.6298, 21.3069, -157.8583)


class LoadFuelStationsCommandTests(TestCase):
    """Tests for CSV ingestion, deduplication, and US filtering."""

    def setUp(self) -> None:
        set_us_place_index_for_tests(
            USPlaceIndex(
                city_coords={
                    ("big cabin", "OK"): (36.5442, -95.2225),
                    ("tomah", "WI"): (43.9786, -90.5040),
                },
                compact_coords={
                    ("bigcabin", "OK"): (36.5442, -95.2225),
                    ("tomah", "WI"): (43.9786, -90.5040),
                },
            )
        )

    def tearDown(self) -> None:
        set_us_place_index_for_tests(None)
        invalidate_station_index()

    def test_loads_deduplicates_and_filters_non_us(self) -> None:
        csv_content = (
            "OPIS Truckstop ID,Truckstop Name,Address,City,State,Rack ID,Retail Price\n"
            '7,WOODSHED OF BIG CABIN,"I-44, EXIT 283",Big Cabin   ,OK,307,3.199\n'
            '7,WOODSHED OF BIG CABIN,"I-44, EXIT 283",Big Cabin,OK,307,3.00733333\n'
            '9,KWIK TRIP #796,"I-94, EXIT 143",Tomah,WI,420,3.287\n'
            "629,FLYING J #850,TCH-16,Edmonton,AB,80,4.399\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as tmp:
            tmp.write(csv_content)
            tmp_path = tmp.name

        try:
            call_command("load_fuel_stations", csv=tmp_path, skip_remote_geocode=True)
        finally:
            Path(tmp_path).unlink(missing_ok=True)

        self.assertEqual(FuelStation.objects.count(), 2)
        woodshed = FuelStation.objects.get(opis_id=7)
        self.assertEqual(woodshed.city, "Big Cabin")
        self.assertAlmostEqual(woodshed.retail_price, 3.00733333, places=5)
        self.assertAlmostEqual(woodshed.latitude, 36.5442, places=3)


class RouteAPITests(TestCase):
    """End-to-end API tests with mocked OSRM and seeded fuel stations."""

    def setUp(self) -> None:
        cache.clear()
        self.client = APIClient()
        set_us_place_index_for_tests(
            USPlaceIndex(
                city_coords={
                    ("chicago", "IL"): (41.8781, -87.6298),
                    ("denver", "CO"): (39.7392, -104.9903),
                },
                compact_coords={
                    ("chicago", "IL"): (41.8781, -87.6298),
                    ("denver", "CO"): (39.7392, -104.9903),
                },
            )
        )

        # Seed stations along I-80/I-76 corridor between Chicago and Denver (~1000 mi)
        FuelStation.objects.create(
            opis_id=101,
            name="Des Moines Stop",
            address="I-80 EXIT 136",
            city="Des Moines",
            state="IA",
            retail_price=3.10,
            latitude=41.5868,
            longitude=-93.6250,
        )
        FuelStation.objects.create(
            opis_id=102,
            name="Ogallala Cheap Stop",
            address="I-80 EXIT 126",
            city="Ogallala",
            state="NE",
            retail_price=2.85,
            latitude=41.1281,
            longitude=-101.7196,
        )
        invalidate_station_index()

    def tearDown(self) -> None:
        set_us_place_index_for_tests(None)
        set_station_index_for_tests(None)
        cache.clear()

    @patch("routing.services.osrm.requests.get")
    def test_post_route_returns_map_stops_and_total_cost(self, mock_get: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "code": "Ok",
            "routes": [
                {
                    "distance": 1000.0 * 1609.344,
                    "duration": 54000.0,
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [
                            [-87.6298, 41.8781],   # Chicago (mile 0)
                            [-93.6250, 41.5868],   # Des Moines (~310 mi)
                            [-101.7196, 41.1281],  # Ogallala (~730 mi)
                            [-104.9903, 39.7392],  # Denver (mile 1000)
                        ],
                    },
                }
            ],
        }
        mock_get.return_value = mock_resp

        resp = self.client.post(
            "/api/route/",
            {"start": "Chicago, IL", "finish": "Denver, CO"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()

        self.assertEqual(body["meta"]["external_api_calls"]["total"], 1)
        self.assertEqual(body["meta"]["external_api_calls"]["geocoding"], 0)
        self.assertEqual(body["meta"]["external_api_calls"]["routing"], 1)
        self.assertAlmostEqual(body["route"]["distance_miles"], 1000.0, places=1)
        self.assertEqual(body["fuel_summary"]["stops_count"], 2)
        self.assertAlmostEqual(body["fuel_summary"]["total_gallons_consumed"], 100.0, places=2)
        self.assertAlmostEqual(
            body["fuel_summary"]["total_gallons_purchased_at_stops"],
            50.0,
            places=2,
        )
        self.assertEqual(body["map"]["type"], "FeatureCollection")
        self.assertGreaterEqual(len(body["map"]["features"]), 5)

        # Interactive HTML map view should also succeed using cached route (0 extra API calls)
        map_resp = self.client.get("/api/route/map/?start=Chicago,+IL&finish=Denver,+CO")
        self.assertEqual(map_resp.status_code, 200)
        self.assertIn("text/html", map_resp["Content-Type"])
        self.assertContains(map_resp, "Ogallala Cheap Stop")

    def test_health_and_stations_endpoints(self) -> None:
        health_resp = self.client.get("/api/health/")
        self.assertEqual(health_resp.status_code, 200)
        self.assertEqual(health_resp.json()["loaded_us_stations"], 2)

        stations_resp = self.client.get("/api/stations/?state=NE&max_price=3.0")
        self.assertEqual(stations_resp.status_code, 200)
        self.assertEqual(stations_resp.json()["count"], 1)
        self.assertEqual(stations_resp.json()["stations"][0]["opis_id"], 102)
