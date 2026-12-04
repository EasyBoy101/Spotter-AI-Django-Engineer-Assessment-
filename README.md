# Spotter backend fuel-route assessment

This Django API accepts US city/state locations, requests one driving route
from OSRM, and returns both JSON/GeoJSON and a browser-rendered map with
fuel-stop markers.

## Run locally (Windows PowerShell)

The project uses Django 6.1.4 and Python 3.14.

```powershell
.\.venv\Scripts\Activate.ps1
python manage.py runserver
```

If the virtual environment has not been created:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Request examples

JSON `POST` supports either city/state objects or `"City, ST"` strings:

```json
{
  "start": {"city": "Dallas", "state": "TX"},
  "finish": "Atlanta, GA"
}
```

Send this to `http://127.0.0.1:8000/api/v1/route/`. The same endpoint also
supports a browser-friendly `GET` request:

```text
http://127.0.0.1:8000/api/v1/route/?start=Dallas%2C%20TX&finish=Atlanta%2C%20GA
```

For either `GET` or `POST`, open
`/api/v1/route/map/` to see the rendered Leaflet map. Both URLs accept requests
with or without the trailing slash.

The JSON response contains route distance, estimated whole-trip fuel cost,
actual refuelling purchases, stop details, GeoJSON, routing-call count, and
processing time. Invalid input returns `400`, an infeasible fuel plan returns
`422`, and routing-provider errors return `502`.

Abbreviated short-route response (a 400-mile route at the example corridor
price of $3.25/gallon):

```json
{
  "route_distance_miles": 400.0,
  "fuel_efficiency_mpg": 10.0,
  "maximum_range_miles": 500.0,
  "fuel_cost_usd": 130.0,
  "starting_tank_cost_estimate_usd": 130.0,
  "starting_tank_price_assumption_usd_per_gallon": 3.25,
  "starting_tank_price_source": "cheapest_station_near_route",
  "fuel_gallons_purchased": 0.0,
  "purchased_cost_usd": 0.0,
  "routing_api_calls": 1,
  "processing_ms": 1800.0,
  "fuel_stops": [],
  "map": {
    "type": "FeatureCollection",
    "features": [
      {
        "type": "Feature",
        "properties": {"kind": "route"},
        "geometry": {
          "type": "LineString",
          "coordinates": [[-97.74, 30.27], [-96.80, 32.78]]
        }
      }
    ]
  }
}
```

The numbers and coordinates above illustrate the response shape only; actual
results depend on the requested route and current data.

## Fuel and location assumptions

- The car starts with a full 500-mile tank and achieves 10 miles per gallon.
- `fuel_cost_usd` estimates the total trip cost: the starting-tank fuel used
  is priced at the first recommended stop's price. If there are no stops, it
  uses the cheapest mapped station within 25 miles of the route; if none is
  mapped, it uses the US dataset median. This starting-tank component is
  identified separately in `starting_tank_cost_estimate_usd`.
- `purchased_cost_usd` and `fuel_gallons_purchased` report only the
  additional refuelling purchases made during the trip.
- The planner uses stations within 25 miles of the route and accounts for
  their estimated out-and-back detour when checking the range. It chooses the
  nearest lower-priced viable stop when available, otherwise the lowest-priced
  reachable viable station.
- The assessment CSV contains station city/state and price, but not exact
  coordinates. Each station is therefore represented by its city's 2026 US
  Census Gazetteer centroid, not the station entrance. Several stations in
  one city share a point; the cheapest station in that city is selected.
- Unmatched US CSV rows are excluded from stop candidates; their count and
  the excluded Canadian rows are returned in `data_quality`. Same-named
  places within one state cannot always be distinguished because the source
  CSV has no county or ZIP code.
- Rack IDs are not treated as coordinates. A data check found that the same
  ID can occur across widely separated cities, so using it to discard
  stations would risk removing valid stops.

## Performance and provider limits

The city index, CSV records, cheapest-per-city stations, route geometry, and
route candidate projections are cached in process. Corridor bounding-box
filtering avoids projecting every US city onto every route segment. An
uncached request normally makes one OSRM request; transient network errors or
server errors are retried once, and `routing_api_calls` reports the actual
number of attempts. Repeated identical routes can use the local route cache
and report zero new routing calls.

OSRM's public demo server and OpenTopoMap's raster tiles are used for
assessment/demo purposes. OpenTopoMap does not require an API key, but it is a
shared service and does not guarantee availability. The map displays the
required OpenStreetMap, SRTM, and OpenTopoMap attribution.

The map page requests OpenTopoMap tiles in the browser, using OpenStreetMap
data and SRTM elevation data. These tile requests are separate from the single
OSRM driving-route request made by the API.

## Rebuild the city-coordinate index

Download and extract the 2026 US Census Gazetteer **places** and **county
subdivisions** files from the
[US Census Gazetteer page](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.html),
then run:

```powershell
python scripts\build_city_index.py `
  --places C:\path\to\2026_Gaz_place_national.txt `
  --subdivisions C:\path\to\2026_Gaz_cousubs_national.txt
```

Canonical city names are preferred over derived aliases so, for example, an
alias generated from “Union City” does not override a separate place named
“Union”.

For local development, the default development secret is used only while
`DEBUG` is enabled. Set `DJANGO_SECRET_KEY` before setting `DJANGO_DEBUG=false`.

## Validate

```powershell
python manage.py check
python manage.py test
```
