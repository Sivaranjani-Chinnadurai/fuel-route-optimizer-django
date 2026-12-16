"""URL routing for the fuel route optimization API."""

from django.urls import path

from routing.views import (
    FuelStationListView,
    HealthCheckView,
    RoutePlanView,
    route_map_view,
)

urlpatterns = [
    path("route/", RoutePlanView.as_view(), name="route-plan"),
    path("route/map/", route_map_view, name="route-map"),
    path("stations/", FuelStationListView.as_view(), name="station-list"),
    path("health/", HealthCheckView.as_view(), name="health-check"),
]
