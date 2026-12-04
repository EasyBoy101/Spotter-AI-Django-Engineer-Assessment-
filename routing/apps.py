from django.apps import AppConfig


class RoutingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "routing"

    def ready(self):
        from routing.services import load_city_stations, load_fuel_stations

        load_fuel_stations()
        load_city_stations()
