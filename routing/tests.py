import random
import tempfile
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from urllib.error import URLError
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from routing.services import (
    CityLocation,
    FuelCandidate,
    FuelStation,
    RoutePlanningError,
    RouteProviderError,
    _fetch_route_from_osrm,
    _route_cache,
    build_route_result,
    choose_fuel_stops,
    estimate_trip_fuel_cost,
    fetch_route,
    find_fuel_candidates,
    load_fuel_stations,
    normalize_city,
    resolve_city,
    _cheapest_station_per_city,
)
from scripts.build_city_index import build_index


def make_candidate(city, route_mile, price, truckstop_id, offset=0.0):
    station = FuelStation(
        truckstop_id=truckstop_id,
        name=f"{city} fuel",
        address="Highway exit",
        city=city,
        state="TX",
        price=Decimal(str(price)),
        latitude=32.0,
        longitude=-97.0,
    )
    return FuelCandidate(
        station=station,
        route_mile=route_mile,
        distance_from_route_miles=offset,
    )


class CityNormalizationTests(SimpleTestCase):
    def test_normalizes_accents_and_common_city_name_variants(self):
        self.assertEqual(normalize_city("St. Augustine"), "st augustine")
        self.assertEqual(normalize_city("Fort Worth"), "ft worth")
        self.assertEqual(normalize_city("Cañon City"), "canon city")

    def test_canonical_city_name_wins_over_a_derived_alias(self):
        header = "USPS|NAME|ALAND|INTPTLAT|INTPTLONG\n"
        with tempfile.TemporaryDirectory() as directory:
            places = Path(directory) / "places.txt"
            subdivisions = Path(directory) / "subdivisions.txt"
            places.write_text(
                header
                + "AL|Union city|100|32.0|-86.0\n"
                + "AL|Union City city|1000|34.0|-87.0\n",
                encoding="utf-8",
            )
            subdivisions.write_text(header, encoding="utf-8")

            index = build_index(places, subdivisions)

        self.assertEqual(index["AL|union"]["city"], "Union city")


class FuelPlanningTests(SimpleTestCase):
    def test_selects_lowest_price_station_reachable_from_full_starting_tank(self):
        candidates = [
            make_candidate("City A", 250, "3.50", "1"),
            make_candidate("City B", 400, "2.50", "2"),
            make_candidate("City C", 760, "3.80", "3"),
        ]

        stops, gallons, cost = choose_fuel_stops(candidates, 1100)

        self.assertEqual([stop["truckstop_id"] for stop in stops], ["2", "3"])
        self.assertAlmostEqual(gallons, 60.0)
        self.assertEqual(cost, Decimal("176.00"))

    def test_keeps_the_cheapest_station_record_for_a_city_coordinate(self):
        stations = [
            FuelStation(
                truckstop_id="expensive",
                name="Expensive station",
                address="Exit 1",
                city="Austin",
                state="TX",
                price=Decimal("4.00"),
                latitude=0.1,
                longitude=0.5,
            ),
            FuelStation(
                truckstop_id="cheap",
                name="Cheap station",
                address="Exit 2",
                city="Austin",
                state="TX",
                price=Decimal("3.00"),
                latitude=0.1,
                longitude=0.5,
            ),
        ]

        candidates = find_fuel_candidates(
            [[0, 0], [1, 0]],
            _cheapest_station_per_city(stations),
            route_distance_miles=100,
        )

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].station.truckstop_id, "cheap")
        self.assertAlmostEqual(candidates[0].route_mile, 50.0)

    def test_does_not_buy_fuel_for_a_trip_within_the_starting_range(self):
        stops, gallons, cost = choose_fuel_stops([], 400)

        self.assertEqual(stops, [])
        self.assertEqual(gallons, 0.0)
        self.assertEqual(cost, Decimal("0.00"))

    def test_short_trip_estimates_the_fuel_used_from_the_starting_tank(self):
        corridor_station = make_candidate("City A", 100, "3.25", "1")

        total_cost, starting_cost, price, price_source = estimate_trip_fuel_cost(
            400,
            [],
            Decimal("0.00"),
            [corridor_station],
            [corridor_station.station],
        )

        self.assertEqual(total_cost, Decimal("130.00"))
        self.assertEqual(starting_cost, Decimal("130.00"))
        self.assertEqual(price, Decimal("3.25"))
        self.assertEqual(price_source, "cheapest_station_near_route")

    def test_trip_estimate_adds_initial_tank_cost_to_refuel_purchases(self):
        candidates = [
            make_candidate("City A", 250, "3.50", "1"),
            make_candidate("City B", 400, "2.50", "2"),
            make_candidate("City C", 760, "3.80", "3"),
        ]
        stops, _, purchased_cost = choose_fuel_stops(candidates, 1100)

        total_cost, starting_cost, _, _ = estimate_trip_fuel_cost(
            1100,
            stops,
            purchased_cost,
            candidates,
            [candidate.station for candidate in candidates],
        )

        self.assertEqual(starting_cost, Decimal("125.00"))
        self.assertEqual(purchased_cost, Decimal("176.00"))
        self.assertEqual(total_cost, Decimal("301.00"))

    def test_short_trip_uses_dataset_median_when_no_station_is_near_route(self):
        stations = [
            make_candidate("City A", 100, "3.00", "1").station,
            make_candidate("City B", 200, "5.00", "2").station,
        ]

        total_cost, starting_cost, price, price_source = estimate_trip_fuel_cost(
            100,
            [],
            Decimal("0.00"),
            [],
            stations,
        )

        self.assertEqual(price, Decimal("4.00"))
        self.assertEqual(starting_cost, Decimal("40.00"))
        self.assertEqual(total_cost, Decimal("40.00"))
        self.assertEqual(price_source, "median_us_station_price")

    def test_reports_when_no_fuel_stations_can_complete_the_route(self):
        with self.assertRaises(RoutePlanningError):
            choose_fuel_stops([], 900)

    def test_reports_when_a_station_gap_exceeds_the_maximum_range(self):
        candidates = [
            make_candidate("City A", 100, "3.00", "1"),
            make_candidate("City B", 700, "3.00", "2"),
        ]

        with self.assertRaises(RoutePlanningError):
            choose_fuel_stops(candidates, 1100)

    def test_planned_stops_keep_every_leg_within_the_vehicle_range(self):
        for seed in range(20):
            generator = random.Random(seed)
            candidates = [
                make_candidate(
                    f"City {mile}",
                    mile,
                    f"{generator.uniform(2.5, 5.0):.3f}",
                    str(mile),
                )
                for mile in range(100, 1600, 200)
            ]
            stops, _, _ = choose_fuel_stops(candidates, 1700)

            remaining_range = 500.0
            previous_mile = 0.0
            for stop in stops:
                distance = stop["route_mile"] - previous_mile
                self.assertLessEqual(distance, remaining_range + 1.0)
                remaining_range -= distance
                remaining_range += stop["gallons_purchased"] * 10
                self.assertLessEqual(remaining_range, 501.0)
                previous_mile = stop["route_mile"]

            self.assertLessEqual(1700 - previous_mile, remaining_range + 1.0)

    def test_station_loading_excludes_non_us_rows_and_reports_unmatched_rows(self):
        stations, quality = load_fuel_stations()

        self.assertGreaterEqual(quality["fuel_station_rows_loaded"], 7238)
        self.assertEqual(quality["non_us_station_rows_excluded"], 620)
        self.assertEqual(
            quality["fuel_station_rows_loaded"]
            + quality["us_station_rows_missing_city_coordinates"],
            7531,
        )
        self.assertGreater(quality["fuel_station_cities_loaded"], 0)

    def test_city_index_resolves_common_major_us_cities(self):
        cities = [
            ("New York", "NY"),
            ("Los Angeles", "CA"),
            ("Chicago", "IL"),
            ("Houston", "TX"),
            ("Phoenix", "AZ"),
            ("Boise", "ID"),
            ("Indianapolis", "IN"),
            ("Nashville", "TN"),
            ("Honolulu", "HI"),
            ("Anchorage", "AK"),
        ]

        for city, state in cities:
            with self.subTest(city=city, state=state):
                self.assertEqual(resolve_city(city, state).state, state)


class RouteApiTests(SimpleTestCase):
    @patch("routing.views.resolve_city")
    @patch("routing.views.build_route_result")
    def test_route_api_validates_request_and_returns_route_result(
        self,
        build_route_result,
        resolve_city,
    ):
        resolve_city.side_effect = [
            CityLocation("Austin", "TX", 30.2672, -97.7431),
            CityLocation("Dallas", "TX", 32.7767, -96.7970),
        ]
        build_route_result.return_value = {"route_distance_miles": 100.0}

        response = self.client.post(
            "/api/v1/route/",
            data={
                "start": {"city": "Austin", "state": "TX"},
                "finish": {"city": "Dallas", "state": "TX"},
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["route_distance_miles"], 100.0)
        self.assertIn("processing_ms", response.json())
        self.assertEqual(resolve_city.call_count, 2)

    @patch("routing.views.resolve_city")
    @patch("routing.views.build_route_result")
    def test_post_accepts_city_state_strings_without_a_trailing_slash(
        self,
        build_route_result,
        resolve_city,
    ):
        resolve_city.side_effect = [
            CityLocation("Austin", "TX", 30.2672, -97.7431),
            CityLocation("Dallas", "TX", 32.7767, -96.7970),
        ]
        build_route_result.return_value = {"route_distance_miles": 200.0}

        response = self.client.post(
            "/api/v1/route",
            data={
                "start": "Austin, TX",
                "finish": "Dallas, TX",
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(resolve_city.call_count, 2)

    @patch("routing.views.resolve_city")
    @patch("routing.views.build_route_result")
    def test_get_accepts_city_state_query_parameters(
        self,
        build_route_result,
        resolve_city,
    ):
        resolve_city.side_effect = [
            CityLocation("Austin", "TX", 30.2672, -97.7431),
            CityLocation("Dallas", "TX", 32.7767, -96.7970),
        ]
        build_route_result.return_value = {"route_distance_miles": 200.0}

        response = self.client.get(
            "/api/v1/route/?start=Austin%2C%20TX&finish=Dallas%2C%20TX"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["route_distance_miles"], 200.0)

    @patch("routing.views.resolve_city")
    @patch("routing.views.build_route_result")
    def test_rejects_identical_start_and_finish_before_routing(
        self,
        build_route_result,
        resolve_city,
    ):
        location = CityLocation("Austin", "TX", 30.2672, -97.7431)
        resolve_city.return_value = location

        response = self.client.post(
            "/api/v1/route/",
            data={
                "start": {"city": "Austin", "state": "TX"},
                "finish": {"city": "Austin", "state": "TX"},
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        build_route_result.assert_not_called()

    @patch("routing.views.build_route_result")
    @patch("routing.views.resolve_city")
    def test_returns_502_when_the_routing_provider_fails(
        self,
        resolve_city,
        build_route_result,
    ):
        resolve_city.side_effect = [
            CityLocation("Austin", "TX", 30.2672, -97.7431),
            CityLocation("Dallas", "TX", 32.7767, -96.7970),
        ]
        build_route_result.side_effect = RouteProviderError("provider unavailable")

        response = self.client.get(
            "/api/v1/route/?start=Austin%2C%20TX&finish=Dallas%2C%20TX"
        )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"], "provider unavailable")

    @patch("routing.views.build_route_result")
    @patch("routing.views.resolve_city")
    def test_returns_422_when_no_fuel_plan_is_feasible(
        self,
        resolve_city,
        build_route_result,
    ):
        resolve_city.side_effect = [
            CityLocation("Austin", "TX", 30.2672, -97.7431),
            CityLocation("Dallas", "TX", 32.7767, -96.7970),
        ]
        build_route_result.side_effect = RoutePlanningError("no feasible plan")

        response = self.client.post(
            "/api/v1/route/",
            data={
                "start": "Austin, TX",
                "finish": "Dallas, TX",
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"], "no feasible plan")

    @patch("routing.views.resolve_city")
    @patch("routing.views.build_route_result")
    def test_map_endpoint_returns_a_rendered_leaflet_map(
        self,
        build_route_result,
        resolve_city,
    ):
        resolve_city.side_effect = [
            CityLocation("Austin", "TX", 30.2672, -97.7431),
            CityLocation("Dallas", "TX", 32.7767, -96.7970),
        ]
        build_route_result.return_value = {
            "start": {"city": "Austin", "state": "TX"},
            "finish": {"city": "Dallas", "state": "TX"},
            "route_distance_miles": 200.0,
            "fuel_cost_usd": 40.0,
            "fuel_stops": [],
            "map": {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"kind": "route"},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[-97.7, 30.2], [-96.8, 32.7]],
                        },
                    },
                    {
                        "type": "Feature",
                        "properties": {
                            "kind": "start",
                            "city": "Austin",
                            "state": "TX",
                        },
                        "geometry": {
                            "type": "Point",
                            "coordinates": [-97.7, 30.2],
                        },
                    },
                ],
            },
        }

        response = self.client.post(
            "/api/v1/route/map",
            data={
                "start": "Austin, TX",
                "finish": "Dallas, TX",
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/html"))
        self.assertContains(response, "leaflet")
        self.assertContains(response, "route-result")
        self.assertContains(response, ".tile.opentopomap.org")
        self.assertContains(response, "OpenTopoMap")
        self.assertContains(response, "CC-BY-SA")

    def test_route_api_returns_a_clear_error_for_invalid_json(self):
        response = self.client.post(
            "/api/v1/route/",
            data="{",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())

    @patch("routing.views.resolve_city")
    @patch("routing.views.build_route_result")
    def test_route_api_returns_400_for_an_unknown_city(
        self,
        build_route_result,
        resolve_city,
    ):
        resolve_city.side_effect = ValueError("unknown city")

        response = self.client.post(
            "/api/v1/route/",
            data={
                "start": "Nowhere, TX",
                "finish": "Dallas, TX",
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "unknown city")
        build_route_result.assert_not_called()

    def test_route_api_rejects_non_us_state_codes(self):
        response = self.client.post(
            "/api/v1/route/",
            data={
                "start": {"city": "Toronto", "state": "ON"},
                "finish": {"city": "Boston", "state": "MA"},
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)

    def test_route_api_rejects_get_without_both_locations(self):
        response = self.client.get("/api/v1/route/?start=Austin%2C%20TX")

        self.assertEqual(response.status_code, 400)

    def test_route_api_rejects_unsupported_methods(self):
        response = self.client.put("/api/v1/route/")

        self.assertEqual(response.status_code, 405)

    @patch("routing.services.load_city_stations")
    @patch("routing.services.load_fuel_stations")
    @patch("routing.services.fetch_route")
    def test_build_route_result_returns_geojson_and_full_trip_cost(
        self,
        fetch_route_mock,
        load_fuel_stations_mock,
        load_city_stations_mock,
    ):
        start = CityLocation("Austin", "TX", 30.2672, -97.7431)
        finish = CityLocation("Dallas", "TX", 32.7767, -96.7970)
        station = FuelStation(
            truckstop_id="100",
            name="Austin fuel",
            address="Highway 1",
            city="Austin",
            state="TX",
            price=Decimal("3.25"),
            latitude=start.latitude,
            longitude=start.longitude,
        )
        route = {
            "geometry": {
                "type": "LineString",
                "coordinates": [
                    [start.longitude, start.latitude],
                    [finish.longitude, finish.latitude],
                ],
            },
            "coordinates": [
                [start.longitude, start.latitude],
                [finish.longitude, finish.latitude],
            ],
            "distance_miles": 400.0,
        }
        fetch_route_mock.return_value = (route, 1)
        quality = {"fuel_station_rows_loaded": 1}
        load_fuel_stations_mock.return_value = ((station,), quality)
        load_city_stations_mock.return_value = (station,)

        result = build_route_result(start, finish)

        self.assertEqual(result["fuel_cost_usd"], 130.0)
        self.assertEqual(result["purchased_cost_usd"], 0.0)
        self.assertEqual(result["routing_api_calls"], 1)
        self.assertEqual(result["map"]["type"], "FeatureCollection")
        self.assertEqual(
            [feature["properties"]["kind"] for feature in result["map"]["features"]],
            ["route", "start", "finish"],
        )


class RoutingProviderTests(SimpleTestCase):
    def test_osrm_error_payload_is_reported_as_a_provider_error(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"code":"NoRoute"}'
        start = CityLocation("Austin", "TX", 30.2672, -97.7431)
        finish = CityLocation("Dallas", "TX", 32.7767, -96.7970)

        with patch("routing.services.urlopen", return_value=response):
            with self.assertRaises(RouteProviderError):
                _fetch_route_from_osrm(start, finish)

    def test_invalid_osrm_geometry_is_reported_as_a_provider_error(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = (
            b'{"code":"Ok","routes":[{"distance":100,'
            b'"geometry":{"type":"Point","coordinates":[]}}]}'
        )
        start = CityLocation("Austin", "TX", 30.2672, -97.7431)
        finish = CityLocation("Dallas", "TX", 32.7767, -96.7970)

        with patch("routing.services.urlopen", return_value=response):
            with self.assertRaises(RouteProviderError):
                _fetch_route_from_osrm(start, finish)

    def test_identical_route_requests_use_the_local_route_cache(self):
        _route_cache.clear()
        start = CityLocation("Austin", "TX", 30.2672, -97.7431)
        finish = CityLocation("Dallas", "TX", 32.7767, -96.7970)
        route = {"geometry": {}, "coordinates": [], "distance_miles": 1.0}

        with patch(
            "routing.services._fetch_route_from_osrm",
            return_value=route,
        ) as fetch_mock:
            first_route, first_calls = fetch_route(start, finish)
            second_route, second_calls = fetch_route(start, finish)

        self.assertIs(first_route, second_route)
        self.assertEqual(first_calls, 1)
        self.assertEqual(second_calls, 0)
        fetch_mock.assert_called_once_with(start, finish)

    def test_retries_a_transient_route_network_failure_once(self):
        _route_cache.clear()
        start = CityLocation("Dallas", "TX", 32.7767, -96.7970)
        finish = CityLocation("Atlanta", "GA", 33.7490, -84.3880)
        route = {"geometry": {}, "coordinates": [], "distance_miles": 1.0}
        transient_error = RouteProviderError("provider unavailable")
        transient_error.__cause__ = URLError("temporary network failure")

        with (
            patch(
                "routing.services._fetch_route_from_osrm",
                side_effect=[transient_error, route],
            ) as fetch_mock,
            patch("routing.services.sleep"),
        ):
            result, calls = fetch_route(start, finish)

        self.assertIs(result, route)
        self.assertEqual(calls, 2)
        self.assertEqual(fetch_mock.call_count, 2)

    def test_does_not_retry_a_non_transient_route_failure(self):
        _route_cache.clear()
        start = CityLocation("Dallas", "TX", 32.7767, -96.7970)
        finish = CityLocation("Atlanta", "GA", 33.7490, -84.3880)

        with patch(
            "routing.services._fetch_route_from_osrm",
            side_effect=RouteProviderError("no route"),
        ) as fetch_mock:
            with self.assertRaises(RouteProviderError):
                fetch_route(start, finish)

        fetch_mock.assert_called_once_with(start, finish)
