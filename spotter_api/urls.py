from django.urls import path

from routing.views import route_api, route_map_api


urlpatterns = [
    path("api/v1/route/", route_api, name="route-api"),
    path("api/v1/route", route_api, name="route-api-no-slash"),
    path("api/v1/route/map/", route_map_api, name="route-map-api"),
    path("api/v1/route/map", route_map_api, name="route-map-api-no-slash"),
]
