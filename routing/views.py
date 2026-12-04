import json
import re
from time import perf_counter

from django.http import HttpResponse, JsonResponse
from django.utils.html import json_script
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from routing.services import (
    RoutePlanningError,
    RouteProviderError,
    US_STATES,
    build_route_result,
    resolve_city,
)


_CITY_STATE_PATTERN = re.compile(r"^\s*(.+?),\s*([A-Za-z]{2})\s*$")


def _read_location(value, field_name):
    if isinstance(value, str):
        match = _CITY_STATE_PATTERN.fullmatch(value)
        if match is None:
            raise ValueError(
                f"'{field_name}' must be a city and two-letter state, "
                "for example 'Austin, TX'."
            )
        city, state = match.groups()
    elif isinstance(value, dict):
        city = value.get("city")
        state = value.get("state")
    else:
        raise ValueError(
            f"'{field_name}' must be a city/state string or an object "
            "with city and state."
        )

    if not isinstance(city, str) or not city.strip():
        raise ValueError(f"'{field_name}.city' must be a non-empty string.")
    if not isinstance(state, str) or len(state.strip()) != 2:
        raise ValueError(f"'{field_name}.state' must be a two-letter US state code.")
    state = state.strip().upper()
    if state not in US_STATES:
        raise ValueError(f"'{field_name}.state' is not a US state code.")
    return resolve_city(city.strip(), state)


def _request_locations(request):
    if request.method == "GET":
        start_value = request.GET.get("start")
        finish_value = request.GET.get("finish")
    else:
        try:
            payload = json.loads(request.body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("The request body must contain valid JSON.") from exc
        if not isinstance(payload, dict):
            raise ValueError("The request body must be a JSON object.")
        start_value = payload.get("start")
        finish_value = payload.get("finish")

    start = _read_location(start_value, "start")
    finish = _read_location(finish_value, "finish")
    if (start.latitude, start.longitude) == (finish.latitude, finish.longitude):
        raise ValueError("Start and finish locations must be different.")
    return start, finish


def _render_map(result):
    result_script = str(json_script(result, "route-result"))
    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Fuel route map</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
  <style>
    body {{ margin: 0; font: 16px system-ui, sans-serif; }}
    #summary {{ padding: 12px 16px; }}
    #map {{ height: calc(100vh - 76px); min-height: 360px; }}
  </style>
</head>
<body>
  <div id="summary" aria-live="polite"></div>
  <div id="map" role="application" aria-label="Driving route and fuel stops"></div>
  {result_script}
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const result = JSON.parse(document.getElementById("route-result").textContent);
    const summary = document.getElementById("summary");
    summary.textContent =
      `${{result.start.city}}, ${{result.start.state}} to ` +
      `${{result.finish.city}}, ${{result.finish.state}} · ` +
      `${{result.route_distance_miles}} miles · ` +
      `Estimated fuel cost $${{result.fuel_cost_usd.toFixed(2)}} · ` +
      `${{result.routing_api_calls}} routing calls · ` +
      `${{result.processing_ms}} ms`;

    const map = L.map("map");
    L.tileLayer("https://{{s}}.tile.opentopomap.org/{{z}}/{{x}}/{{y}}.png", {{
      attribution: 'Map data: &copy; <a href="https://openstreetmap.org/copyright">OpenStreetMap</a> contributors, SRTM | Map style: &copy; <a href="https://opentopomap.org">OpenTopoMap</a> (<a href="https://creativecommons.org/licenses/by-sa/3.0/">CC-BY-SA</a>)',
      subdomains: "abc",
      maxZoom: 17
    }}).addTo(map);

    const layer = L.geoJSON(result.map, {{
      style: feature => feature.properties.kind === "route"
        ? {{ color: "#1769aa", weight: 5 }}
        : {{}},
      pointToLayer: (feature, latlng) => L.circleMarker(latlng, {{
        radius: feature.properties.kind === "fuel_stop" ? 8 : 6,
        color: feature.properties.kind === "fuel_stop" ? "#b42318" : "#1b7f3a",
        fillOpacity: 0.9
      }}),
      onEachFeature: (feature, marker) => {{
        const properties = feature.properties;
        const popup = document.createElement("div");
        popup.textContent = properties.kind === "fuel_stop"
          ? `${{properties.name}} · $${{properties.price_per_gallon_usd}}/gal`
          : properties.kind === "route"
            ? "Driving route"
            : `${{properties.kind}}: ${{properties.city}}, ${{properties.state}}`;
        marker.bindPopup(popup);
      }}
    }}).addTo(map);
    map.fitBounds(layer.getBounds(), {{ padding: [24, 24] }});
  </script>
</body>
</html>"""
    return HttpResponse(page, content_type="text/html; charset=utf-8")


def _handle_route(request, render_map=False):
    started = perf_counter()
    try:
        start, finish = _request_locations(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    try:
        result = build_route_result(start, finish)
    except RouteProviderError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    except RoutePlanningError as exc:
        return JsonResponse({"error": str(exc)}, status=422)

    result["processing_ms"] = round((perf_counter() - started) * 1000, 2)
    if render_map:
        return _render_map(result)
    return JsonResponse(result)


@csrf_exempt
@require_http_methods(["GET", "POST"])
def route_api(request):
    return _handle_route(request)


@csrf_exempt
@require_http_methods(["GET", "POST"])
def route_map_api(request):
    return _handle_route(request, render_map=True)
