import csv
import json
import math
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from threading import RLock
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings

from routing.location_names import normalize_city


MAX_RANGE_MILES = 500.0
FUEL_EFFICIENCY_MPG = 10.0
MAX_STATION_DISTANCE_MILES = 25.0
MAX_ROUTE_SAMPLES = 1200
MILES_PER_METER = 1 / 1609.344
EARTH_RADIUS_MILES = 3958.7613
UPSTREAM_TIMEOUT_SECONDS = 8
ROUTE_MAX_ATTEMPTS = 2
ROUTE_RETRY_DELAY_SECONDS = 0.25
ROUTE_CACHE_MAXSIZE = 32
US_STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN "
    "MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA "
    "WA WV WI WY DC".split()
)


class UnknownLocationError(ValueError):
    pass


class RouteProviderError(RuntimeError):
    pass


class RoutePlanningError(RuntimeError):
    pass


@dataclass(frozen=True)
class CityLocation:
    city: str
    state: str
    latitude: float
    longitude: float


@dataclass(frozen=True)
class FuelStation:
    truckstop_id: str
    name: str
    address: str
    city: str
    state: str
    price: Decimal
    latitude: float
    longitude: float


@dataclass(frozen=True)
class FuelCandidate:
    station: FuelStation
    route_mile: float
    distance_from_route_miles: float


_route_cache = OrderedDict()
_route_cache_lock = RLock()


@lru_cache(maxsize=1)
def load_city_index():
    path = settings.BASE_DIR / "data" / "us_city_coordinates.json"
    with path.open(encoding="utf-8") as file:
        rows = json.load(file)
    return {
        key: CityLocation(
            city=value["city"],
            state=value["state"],
            latitude=float(value["latitude"]),
            longitude=float(value["longitude"]),
        )
        for key, value in rows.items()
    }


def resolve_city(city, state):
    state = state.upper()
    key = f"{state}|{normalize_city(city)}"
    location = load_city_index().get(key)
    if location is None:
        raise UnknownLocationError(
            f"Could not find '{city}, {state}' in the local US city index."
        )
    return CityLocation(
        city=city.strip(),
        state=state,
        latitude=location.latitude,
        longitude=location.longitude,
    )


@lru_cache(maxsize=1)
def load_fuel_stations():
    path = settings.BASE_DIR / "fuel-prices-for-be-assessment.csv"
    stations = []
    missing_location_rows = 0
    excluded_non_us_rows = 0
    city_index = load_city_index()

    with path.open(encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file):
            state = row["State"].strip().upper()
            if state not in US_STATES:
                excluded_non_us_rows += 1
                continue

            city = row["City"].strip()
            location_key = f"{state}|{normalize_city(city)}"
            location = city_index.get(location_key)
            if location is None:
                missing_location_rows += 1
                continue

            stations.append(
                FuelStation(
                    truckstop_id=row["OPIS Truckstop ID"].strip(),
                    name=row["Truckstop Name"].strip(),
                    address=row["Address"].strip(),
                    city=city,
                    state=state,
                    price=Decimal(row["Retail Price"].strip()),
                    latitude=location.latitude,
                    longitude=location.longitude,
                )
            )

    city_stations = _cheapest_station_per_city(stations)
    quality = {
        "fuel_station_rows_loaded": len(stations),
        "fuel_station_cities_loaded": len(city_stations),
        "us_station_rows_missing_city_coordinates": missing_location_rows,
        "non_us_station_rows_excluded": excluded_non_us_rows,
        "station_coordinates": "2026 US Census place or county-subdivision centroid",
    }
    return tuple(stations), quality


def _cheapest_station_per_city(stations):
    cheapest_by_city = {}
    for station in stations:
        key = (station.state, normalize_city(station.city))
        current = cheapest_by_city.get(key)
        if current is None or (station.price, station.truckstop_id) < (
            current.price,
            current.truckstop_id,
        ):
            cheapest_by_city[key] = station
    return tuple(cheapest_by_city.values())


@lru_cache(maxsize=1)
def load_city_stations():
    stations, _ = load_fuel_stations()
    return _cheapest_station_per_city(stations)


def _fetch_route_from_osrm(start, finish):
    coordinates = (
        f"{start.longitude:.6f},{start.latitude:.6f};"
        f"{finish.longitude:.6f},{finish.latitude:.6f}"
    )
    query = urlencode(
        {
            "overview": "full",
            "geometries": "geojson",
            "steps": "false",
        }
    )
    url = f"{settings.OSRM_BASE_URL}/route/v1/driving/{coordinates}?{query}"
    request = Request(url, headers={"User-Agent": "SpotterAI-FuelRouteAssessment/1.0"})

    try:
        with urlopen(request, timeout=UPSTREAM_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError) as exc:
        raise RouteProviderError("The routing service could not be reached.") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RouteProviderError("The routing service returned invalid JSON.") from exc

    if not isinstance(payload, dict):
        raise RouteProviderError("The routing service returned an invalid response.")
    routes = payload.get("routes")
    if payload.get("code") != "Ok" or not isinstance(routes, list) or not routes:
        raise RouteProviderError("The routing service could not find a driving route.")

    route = routes[0]
    if not isinstance(route, dict):
        raise RouteProviderError("The routing service returned an invalid route.")
    geometry = route.get("geometry", {})
    if not isinstance(geometry, dict):
        raise RouteProviderError("The routing service returned an invalid route.")
    coordinates = geometry.get("coordinates")
    distance_meters = route.get("distance")
    if (
        geometry.get("type") != "LineString"
        or not isinstance(coordinates, list)
        or len(coordinates) < 2
        or not isinstance(distance_meters, (int, float))
        or not math.isfinite(distance_meters)
        or distance_meters < 0
        or not all(
            isinstance(coordinate, list)
            and len(coordinate) == 2
            and all(
                isinstance(value, (int, float)) and math.isfinite(value)
                for value in coordinate
            )
            and -180 <= coordinate[0] <= 180
            and -90 <= coordinate[1] <= 90
            for coordinate in coordinates
        )
    ):
        raise RouteProviderError("The routing service returned an invalid route.")

    return {
        "geometry": geometry,
        "coordinates": coordinates,
        "distance_miles": distance_meters * MILES_PER_METER,
    }


def fetch_route(start, finish):
    key = (
        round(start.latitude, 6),
        round(start.longitude, 6),
        round(finish.latitude, 6),
        round(finish.longitude, 6),
    )
    with _route_cache_lock:
        cached_route = _route_cache.get(key)
        if cached_route is not None:
            _route_cache.move_to_end(key)
            return cached_route, 0

    attempts = 0
    while True:
        attempts += 1
        try:
            route = _fetch_route_from_osrm(start, finish)
            break
        except RouteProviderError as exc:
            cause = exc.__cause__
            if isinstance(cause, HTTPError):
                retryable = cause.code == 429 or 500 <= cause.code < 600
            else:
                retryable = isinstance(cause, (URLError, TimeoutError))
            if not retryable or attempts >= ROUTE_MAX_ATTEMPTS:
                raise
            sleep(ROUTE_RETRY_DELAY_SECONDS)

    with _route_cache_lock:
        _route_cache[key] = route
        _route_cache.move_to_end(key)
        while len(_route_cache) > ROUTE_CACHE_MAXSIZE:
            _route_cache.popitem(last=False)
    return route, attempts


def _haversine_miles(first, second):
    longitude_a, latitude_a = first
    longitude_b, latitude_b = second
    latitude_delta = math.radians(latitude_b - latitude_a)
    longitude_delta = math.radians(longitude_b - longitude_a)
    latitude_a = math.radians(latitude_a)
    latitude_b = math.radians(latitude_b)
    value = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(latitude_a)
        * math.cos(latitude_b)
        * math.sin(longitude_delta / 2) ** 2
    )
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(value))


def _route_samples(coordinates, route_distance_miles=None):
    cumulative_miles = [0.0]
    for first, second in zip(coordinates, coordinates[1:]):
        cumulative_miles.append(
            cumulative_miles[-1] + _haversine_miles(first, second)
        )

    if route_distance_miles is not None and cumulative_miles[-1] > 0:
        scale = route_distance_miles / cumulative_miles[-1]
        cumulative_miles = [distance * scale for distance in cumulative_miles]

    stride = max(1, math.ceil((len(coordinates) - 1) / MAX_ROUTE_SAMPLES))
    indices = list(range(0, len(coordinates), stride))
    if indices[-1] != len(coordinates) - 1:
        indices.append(len(coordinates) - 1)
    return [
        (coordinates[index], cumulative_miles[index])
        for index in indices
    ]


def _project_city_to_route(longitude, latitude, samples):
    cosine = math.cos(math.radians(latitude))
    best_distance = math.inf
    best_route_mile = 0.0

    for (first, first_mile), (second, second_mile) in zip(
        samples, samples[1:]
    ):
        first_x = (first[0] - longitude) * cosine * 69.172
        first_y = (first[1] - latitude) * 69.0
        second_x = (second[0] - longitude) * cosine * 69.172
        second_y = (second[1] - latitude) * 69.0
        delta_x = second_x - first_x
        delta_y = second_y - first_y
        length_squared = delta_x * delta_x + delta_y * delta_y
        if length_squared == 0:
            fraction = 0.0
        else:
            fraction = max(
                0.0,
                min(
                    1.0,
                    -(first_x * delta_x + first_y * delta_y) / length_squared,
                ),
            )

        closest_x = first_x + fraction * delta_x
        closest_y = first_y + fraction * delta_y
        distance = math.hypot(closest_x, closest_y)
        if distance < best_distance:
            best_distance = distance
            best_route_mile = first_mile + fraction * (second_mile - first_mile)

    return best_route_mile, best_distance


def _find_fuel_candidates(coordinates, stations, route_distance_miles):
    samples = _route_samples(coordinates, route_distance_miles)
    route_longitudes = [coordinate[0] for coordinate in coordinates]
    route_latitudes = [coordinate[1] for coordinate in coordinates]
    minimum_longitude = min(route_longitudes)
    maximum_longitude = max(route_longitudes)
    minimum_latitude = min(route_latitudes)
    maximum_latitude = max(route_latitudes)
    latitude_margin = MAX_STATION_DISTANCE_MILES / 69.0
    candidates = []
    for station in stations:
        if not (
            minimum_latitude - latitude_margin
            <= station.latitude
            <= maximum_latitude + latitude_margin
        ):
            continue

        conservative_latitude = min(
            89.9,
            abs(station.latitude) + latitude_margin,
        )
        longitude_margin = 1.1 * MAX_STATION_DISTANCE_MILES / (
            69.172
            * max(0.2, math.cos(math.radians(conservative_latitude)))
        )
        if not (
            minimum_longitude - longitude_margin
            <= station.longitude
            <= maximum_longitude + longitude_margin
        ):
            continue

        route_mile, offset = _project_city_to_route(
            station.longitude,
            station.latitude,
            samples,
        )
        if offset <= MAX_STATION_DISTANCE_MILES:
            candidates.append(
                FuelCandidate(
                    station=station,
                    route_mile=route_mile,
                    distance_from_route_miles=offset,
                )
            )
    return sorted(
        candidates,
        key=lambda candidate: (
            candidate.route_mile,
            candidate.distance_from_route_miles,
            candidate.station.price,
            candidate.station.truckstop_id,
        ),
    )


@lru_cache(maxsize=16)
def _cached_fuel_candidates(coordinate_key, stations, route_distance_miles):
    return tuple(
        _find_fuel_candidates(
            coordinate_key,
            stations,
            route_distance_miles,
        )
    )


def find_fuel_candidates(coordinates, stations, route_distance_miles=None):
    coordinate_key = tuple(tuple(coordinate) for coordinate in coordinates)
    return list(
        _cached_fuel_candidates(
            coordinate_key,
            tuple(stations),
            route_distance_miles,
        )
    )


def _distance_between_candidates(first, second):
    return (
        max(0.0, second.route_mile - first.route_mile)
        + first.distance_from_route_miles
        + second.distance_from_route_miles
    )


def _distance_from_candidate_to_destination(candidate, route_miles):
    return (
        max(0.0, route_miles - candidate.route_mile)
        + candidate.distance_from_route_miles
    )


def _viable_candidates(candidates, route_miles):
    viable = [False] * len(candidates)
    for index in range(len(candidates) - 1, -1, -1):
        candidate = candidates[index]
        if (
            _distance_from_candidate_to_destination(candidate, route_miles)
            <= MAX_RANGE_MILES
        ):
            viable[index] = True
            continue

        for next_index in range(index + 1, len(candidates)):
            following = candidates[next_index]
            if following.route_mile - candidate.route_mile > MAX_RANGE_MILES:
                break
            if (
                viable[next_index]
                and _distance_between_candidates(candidate, following)
                <= MAX_RANGE_MILES
            ):
                viable[index] = True
                break
    return viable


def _make_fuel_stop(candidate, purchased_range_miles):
    gallons = purchased_range_miles / FUEL_EFFICIENCY_MPG
    cost = (Decimal(str(gallons)) * candidate.station.price).quantize(
        Decimal("0.01")
    )
    station = candidate.station
    return {
        "truckstop_id": station.truckstop_id,
        "name": station.name,
        "address": station.address,
        "city": station.city,
        "state": station.state,
        "price_per_gallon_usd": float(station.price),
        "gallons_purchased": round(gallons, 2),
        "estimated_cost_usd": float(cost),
        "route_mile": round(candidate.route_mile, 1),
        "distance_from_route_miles": round(
            candidate.distance_from_route_miles,
            1,
        ),
        "location": {
            "type": "Point",
            "coordinates": [station.longitude, station.latitude],
        },
    }, gallons, cost


def choose_fuel_stops(candidates, route_miles):
    if route_miles <= MAX_RANGE_MILES:
        return [], 0.0, Decimal("0.00")

    viable = _viable_candidates(candidates, route_miles)
    available = [
        index
        for index, can_reach_finish in enumerate(viable)
        if can_reach_finish
        and candidates[index].route_mile
        + candidates[index].distance_from_route_miles
        <= MAX_RANGE_MILES
    ]
    if not available:
        raise RoutePlanningError(
            "No mapped fuel-station sequence can complete this route within "
            "the vehicle's 500-mile range."
        )

    current_index = None
    remaining_range = MAX_RANGE_MILES
    stops = []
    total_gallons = 0.0
    total_cost = Decimal("0.00")

    for _ in range(len(candidates) + 1):
        if current_index is None:
            if route_miles <= remaining_range:
                return stops, total_gallons, total_cost

            reachable = [
                index
                for index in available
                if candidates[index].route_mile
                + candidates[index].distance_from_route_miles
                <= remaining_range
            ]
            if not reachable:
                raise RoutePlanningError(
                    "No mapped fuel station is reachable with the starting tank."
                )
            target_index = min(
                reachable,
                key=lambda index: (
                    candidates[index].station.price,
                    candidates[index].route_mile,
                    candidates[index].station.truckstop_id,
                ),
            )
            remaining_range -= (
                candidates[target_index].route_mile
                + candidates[target_index].distance_from_route_miles
            )
            current_index = target_index
            continue

        current = candidates[current_index]
        destination_distance = _distance_from_candidate_to_destination(
            current,
            route_miles,
        )
        if destination_distance <= remaining_range:
            return stops, total_gallons, total_cost

        cheaper_reachable = []
        next_reachable = []
        for index in range(current_index + 1, len(candidates)):
            following = candidates[index]
            if following.route_mile - current.route_mile > MAX_RANGE_MILES:
                break
            if not viable[index]:
                continue
            distance = _distance_between_candidates(current, following)
            if distance <= MAX_RANGE_MILES:
                next_reachable.append((index, distance))
                if following.station.price < current.station.price:
                    cheaper_reachable.append((index, distance))

        if cheaper_reachable:
            target_index, target_distance = min(
                cheaper_reachable,
                key=lambda item: (
                    item[1],
                    candidates[item[0]].station.price,
                ),
            )
            purchase_range = max(0.0, target_distance - remaining_range)
            stop, gallons, cost = _make_fuel_stop(current, purchase_range)
            if gallons > 0:
                stops.append(stop)
                total_gallons += gallons
                total_cost += cost
        elif destination_distance <= MAX_RANGE_MILES:
            purchase_range = max(0.0, destination_distance - remaining_range)
            stop, gallons, cost = _make_fuel_stop(current, purchase_range)
            if gallons > 0:
                stops.append(stop)
                total_gallons += gallons
                total_cost += cost
            return stops, total_gallons, total_cost
        else:
            purchase_range = MAX_RANGE_MILES - remaining_range
            stop, gallons, cost = _make_fuel_stop(current, purchase_range)
            if gallons > 0:
                stops.append(stop)
                total_gallons += gallons
                total_cost += cost
            if not next_reachable:
                raise RoutePlanningError(
                    "No mapped fuel station is reachable after refuelling."
                )
            target_index, _ = min(
                next_reachable,
                key=lambda item: (
                    candidates[item[0]].station.price,
                    item[1],
                ),
            )
            target_distance = _distance_between_candidates(
                current,
                candidates[target_index],
            )

        if target_distance > remaining_range + purchase_range:
            raise RoutePlanningError(
                "The selected fuel station exceeds the vehicle's maximum range."
            )
        remaining_range = remaining_range + purchase_range - target_distance
        current_index = target_index

    raise RoutePlanningError("Could not construct a safe sequence of fuel stops.")


def estimate_trip_fuel_cost(
    route_miles,
    stops,
    purchased_cost,
    corridor_candidates,
    stations,
):
    if stops:
        starting_fuel_price = Decimal(
            str(stops[0]["price_per_gallon_usd"])
        )
        price_source = "first_recommended_fuel_stop"
    elif corridor_candidates:
        starting_fuel_price = min(
            candidate.station.price for candidate in corridor_candidates
        )
        price_source = "cheapest_station_near_route"
    else:
        prices = sorted(station.price for station in stations)
        if not prices:
            raise RoutePlanningError(
                "Fuel prices are unavailable, so trip cost cannot be estimated."
            )
        middle = len(prices) // 2
        if len(prices) % 2:
            starting_fuel_price = prices[middle]
        else:
            starting_fuel_price = (prices[middle - 1] + prices[middle]) / 2
        price_source = "median_us_station_price"

    starting_tank_gallons_used = (
        min(max(route_miles, 0.0), MAX_RANGE_MILES) / FUEL_EFFICIENCY_MPG
    )
    starting_tank_cost = (
        Decimal(str(starting_tank_gallons_used)) * starting_fuel_price
    ).quantize(Decimal("0.01"))
    total_trip_cost = (starting_tank_cost + purchased_cost).quantize(
        Decimal("0.01")
    )
    return total_trip_cost, starting_tank_cost, starting_fuel_price, price_source


def build_route_result(start, finish):
    route, routing_api_calls = fetch_route(start, finish)
    stations, quality = load_fuel_stations()
    city_stations = load_city_stations()
    candidates = find_fuel_candidates(
        route["coordinates"],
        city_stations,
        route["distance_miles"],
    )
    stops, gallons, cost = choose_fuel_stops(
        candidates,
        route["distance_miles"],
    )
    total_cost, starting_tank_cost, starting_fuel_price, price_source = (
        estimate_trip_fuel_cost(
            route["distance_miles"],
            stops,
            cost,
            candidates,
            stations,
        )
    )

    features = [
        {
            "type": "Feature",
            "properties": {"kind": "route"},
            "geometry": route["geometry"],
        },
        {
            "type": "Feature",
            "properties": {"kind": "start", "city": start.city, "state": start.state},
            "geometry": {
                "type": "Point",
                "coordinates": [start.longitude, start.latitude],
            },
        },
        {
            "type": "Feature",
            "properties": {
                "kind": "finish",
                "city": finish.city,
                "state": finish.state,
            },
            "geometry": {
                "type": "Point",
                "coordinates": [finish.longitude, finish.latitude],
            },
        },
    ]
    for stop in stops:
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "kind": "fuel_stop",
                    "truckstop_id": stop["truckstop_id"],
                    "name": stop["name"],
                    "price_per_gallon_usd": stop["price_per_gallon_usd"],
                },
                "geometry": stop["location"],
            }
        )

    return {
        "start": {"city": start.city, "state": start.state},
        "finish": {"city": finish.city, "state": finish.state},
        "route_distance_miles": round(route["distance_miles"], 1),
        "routing_api_calls": routing_api_calls,
        "fuel_efficiency_mpg": FUEL_EFFICIENCY_MPG,
        "maximum_range_miles": MAX_RANGE_MILES,
        "starting_fuel_assumption": (
            "Vehicle starts with a full 500-mile tank. The cost of the fuel "
            "used from that tank is estimated at the stated reference price."
        ),
        "starting_tank_cost_estimate_usd": float(starting_tank_cost),
        "starting_tank_price_assumption_usd_per_gallon": float(
            starting_fuel_price
        ),
        "starting_tank_price_source": price_source,
        "fuel_gallons_purchased": round(gallons, 2),
        "purchased_cost_usd": float(cost),
        "fuel_cost_usd": float(total_cost),
        "fuel_stops": stops,
        "map": {"type": "FeatureCollection", "features": features},
        "data_quality": quality,
    }
