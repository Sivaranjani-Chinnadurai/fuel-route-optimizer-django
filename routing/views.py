"""API views and interactive map view for fuel route optimization."""

from __future__ import annotations

from django.shortcuts import render
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from routing.models import FuelStation
from routing.serializers import RoutePlanRequestSerializer
from routing.services.geocoder import (
    GeocodingError,
    GeocodingServiceError,
    LocationNotFoundError,
    LocationOutsideUSAError,
)
from routing.services.optimizer import OptimizationError
from routing.services.osrm import RouteNotFoundError, RoutingServiceError
from routing.services.planner import plan_fuel_route


def _handle_planning_error(exc: Exception) -> tuple[dict, int]:
    if isinstance(exc, (LocationNotFoundError, LocationOutsideUSAError, GeocodingError)):
        return {"error": "geocoding_error", "detail": str(exc)}, status.HTTP_400_BAD_REQUEST
    if isinstance(exc, RouteNotFoundError):
        return {"error": "route_not_found", "detail": str(exc)}, status.HTTP_400_BAD_REQUEST
    if isinstance(exc, OptimizationError):
        return {"error": "optimization_error", "detail": str(exc)}, status.HTTP_422_UNPROCESSABLE_ENTITY
    if isinstance(exc, (GeocodingServiceError, RoutingServiceError)):
        return {"error": "upstream_service_error", "detail": str(exc)}, status.HTTP_502_BAD_GATEWAY
    return {"error": "internal_error", "detail": str(exc)}, status.HTTP_500_INTERNAL_SERVER_ERROR


class RoutePlanView(APIView):
    """
    POST /api/route/ or GET /api/route/?start=...&finish=...

    Returns the driving route, GeoJSON map, optimal fuel stops, and fuel cost summary.
    """

    def get(self, request: Request) -> Response:
        raw_data = {
            "start": request.query_params.get("start", ""),
            "finish": request.query_params.get("finish", ""),
        }
        for opt_key in ("corridor_miles", "initial_fuel_gallons", "stop_penalty_usd", "include_geometry"):
            if opt_key in request.query_params:
                raw_data[opt_key] = request.query_params.get(opt_key)
        return self._process_request(request, raw_data)

    def post(self, request: Request) -> Response:
        return self._process_request(request, request.data)

    def _process_request(self, request: Request, raw_data: dict) -> Response:
        serializer = RoutePlanRequestSerializer(data=raw_data)
        if not serializer.is_valid():
            return Response(
                {"error": "validation_error", "detail": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        data = serializer.validated_data
        base_url = request.build_absolute_uri("/").rstrip("/")

        try:
            result = plan_fuel_route(
                data["start"],
                data["finish"],
                corridor_miles=data["corridor_miles"],
                initial_fuel_gallons=data["initial_fuel_gallons"],
                stop_penalty_usd=data["stop_penalty_usd"],
                include_geometry=data["include_geometry"],
                map_base_url=base_url,
            )
            return Response(result, status=status.HTTP_200_OK)
        except (
            GeocodingError,
            RouteNotFoundError,
            OptimizationError,
            GeocodingServiceError,
            RoutingServiceError,
        ) as exc:
            body, http_status = _handle_planning_error(exc)
            return Response(body, status=http_status)


def route_map_view(request):
    """
    GET /api/route/map/?start=...&finish=...

    Renders an interactive Leaflet map displaying the route and optimal fuel stops.
    """
    raw_data = {
        "start": request.GET.get("start", ""),
        "finish": request.GET.get("finish", ""),
    }
    for opt_key in ("corridor_miles", "initial_fuel_gallons"):
        if opt_key in request.GET:
            raw_data[opt_key] = request.GET.get(opt_key)

    serializer = RoutePlanRequestSerializer(data=raw_data)
    if not serializer.is_valid():
        return render(
            request,
            "routing/map.html",
            {"error_message": f"Invalid route parameters: {serializer.errors}"},
            status=400,
        )

    data = serializer.validated_data
    base_url = request.build_absolute_uri("/").rstrip("/")

    try:
        plan = plan_fuel_route(
            data["start"],
            data["finish"],
            corridor_miles=data["corridor_miles"],
            initial_fuel_gallons=data["initial_fuel_gallons"],
            include_geometry=True,
            map_base_url=base_url,
        )
    except (
        GeocodingError,
        RouteNotFoundError,
        OptimizationError,
        GeocodingServiceError,
        RoutingServiceError,
    ) as exc:
        body, http_status = _handle_planning_error(exc)
        return render(
            request,
            "routing/map.html",
            {"error_message": body["detail"]},
            status=http_status,
        )

    return render(
        request,
        "routing/map.html",
        {
            "plan": plan,
        },
    )


class FuelStationListView(APIView):
    """GET /api/stations/ - Inspect loaded US fuel stations."""

    def get(self, request: Request) -> Response:
        qs = FuelStation.objects.all()

        state = request.query_params.get("state")
        if state:
            qs = qs.filter(state=state.strip().upper())

        city = request.query_params.get("city")
        if city:
            qs = qs.filter(city__icontains=city.strip())

        max_price = request.query_params.get("max_price")
        if max_price:
            try:
                qs = qs.filter(retail_price__lte=float(max_price))
            except ValueError:
                return Response(
                    {"error": "validation_error", "detail": "max_price must be a number."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            limit = min(max(int(request.query_params.get("limit", 50)), 1), 200)
        except ValueError:
            limit = 50

        total_count = qs.count()
        stations = list(
            qs.values(
                "opis_id",
                "name",
                "address",
                "city",
                "state",
                "retail_price",
                "latitude",
                "longitude",
            )[:limit]
        )

        return Response(
            {
                "count": total_count,
                "returned": len(stations),
                "stations": stations,
            },
            status=status.HTTP_200_OK,
        )


class HealthCheckView(APIView):
    """GET /api/health/ - Service readiness and dataset stats."""

    def get(self, request: Request) -> Response:
        total = FuelStation.objects.count()
        geocoded = FuelStation.objects.filter(
            latitude__isnull=False,
            longitude__isnull=False,
        ).count()
        return Response(
            {
                "status": "ok",
                "loaded_us_stations": total,
                "geocoded_us_stations": geocoded,
            },
            status=status.HTTP_200_OK,
        )
