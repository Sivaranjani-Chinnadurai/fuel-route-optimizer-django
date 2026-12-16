"""High-level route & refueling orchestration service."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.core.cache import cache

from routing.services.geocoder import GeocodedLocation, geocode_us_location
from routing.services.optimizer import (
    OptimizationResult,
    optimize_fuel_stops,
    project_stations_onto_route,
)
from routing.services.osrm import RouteResult, fetch_driving_route


def _format_duration(minutes: float) -> str:
    total_mins = max(0, round(minutes))
    hours, mins = divmod(total_mins, 60)
    if hours == 0:
        return f"{mins}m"
    return f"{hours}h {mins:02d}m"


def _build_geojson_map(
    start_loc: GeocodedLocation,
    finish_loc: GeocodedLocation,
    route: RouteResult,
    opt: OptimizationResult,
) -> dict[str, Any]:
    """Assemble a GeoJSON FeatureCollection containing route, endpoints, and fuel stops."""
    features: list[dict[str, Any]] = [
        {
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": route.coordinates_lon_lat,
            },
            "properties": {
                "feature_type": "route",
                "distance_miles": round(route.distance_miles, 2),
                "duration_minutes": round(route.duration_minutes, 1),
                "stroke": "#2563eb",
                "stroke-width": 4,
                "stroke-opacity": 0.85,
            },
        },
        {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [start_loc.longitude, start_loc.latitude],
            },
            "properties": {
                "feature_type": "start",
                "title": f"Start: {start_loc.display_name}",
                "marker-color": "#16a34a",
                "marker-symbol": "star",
            },
        },
        {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [finish_loc.longitude, finish_loc.latitude],
            },
            "properties": {
                "feature_type": "finish",
                "title": f"Finish: {finish_loc.display_name}",
                "marker-color": "#dc2626",
                "marker-symbol": "flag",
            },
        },
    ]

    for idx, stop in enumerate(opt.fuel_stops, start=1):
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [stop.station.longitude, stop.station.latitude],
                },
                "properties": {
                    "feature_type": "fuel_stop",
                    "stop_number": idx,
                    "opis_id": stop.station.opis_id,
                    "name": stop.station.name,
                    "address": stop.station.address,
                    "city": stop.station.city,
                    "state": stop.station.state,
                    "retail_price_per_gallon": round(stop.station.retail_price, 4),
                    "mile_marker": stop.mile_marker,
                    "gallons_purchased": stop.gallons_purchased,
                    "fuel_cost_usd": stop.fuel_cost,
                    "title": (
                        f"Stop #{idx}: {stop.station.name} "
                        f"(${stop.station.retail_price:.3f}/gal, {stop.gallons_purchased:.1f} gal)"
                    ),
                    "marker-color": "#f59e0b",
                    "marker-symbol": "fuel",
                },
            }
        )

    return {
        "type": "FeatureCollection",
        "features": features,
    }


def _location_query_param(raw_loc: Any) -> str:
    if isinstance(raw_loc, dict):
        lat = raw_loc.get("lat") if "lat" in raw_loc else raw_loc.get("latitude")
        lon = raw_loc.get("lon") if "lon" in raw_loc else raw_loc.get("lng", raw_loc.get("longitude"))
        return f"{lat},{lon}"
    return str(raw_loc)


def plan_fuel_route(
    start_input: Any,
    finish_input: Any,
    *,
    corridor_miles: float = settings.DEFAULT_CORRIDOR_MILES,
    initial_fuel_gallons: float = 50.0,
    stop_penalty_usd: float = 3.0,
    include_geometry: bool = True,
    map_base_url: str = "",
) -> dict[str, Any]:
    """
    Geocode start/finish in the USA, fetch 1 OSRM route, optimize fuel stops, and build payload.
    """
    t0 = time.perf_counter()

    cache_payload = json.dumps(
        {
            "start": start_input,
            "finish": finish_input,
            "corridor_miles": corridor_miles,
            "initial_fuel_gallons": initial_fuel_gallons,
            "stop_penalty_usd": stop_penalty_usd,
        },
        sort_keys=True,
    )
    plan_cache_key = "fuel_plan_v2:" + hashlib.sha256(cache_payload.encode("utf-8")).hexdigest()[:24]
    cached_plan = cache.get(plan_cache_key)

    map_query = urlencode(
        {
            "start": _location_query_param(start_input),
            "finish": _location_query_param(finish_input),
            "corridor_miles": corridor_miles,
            "initial_fuel_gallons": initial_fuel_gallons,
        }
    )
    map_url = f"{map_base_url}/api/route/map/?{map_query}" if map_base_url else f"/api/route/map/?{map_query}"

    if cached_plan is not None:
        result = dict(cached_plan)
        result["route"] = dict(result["route"])
        result["route"]["map_url"] = map_url
        if not include_geometry:
            result = _strip_geometry(result)
        result["meta"] = {
            "external_api_calls": {"geocoding": 0, "routing": 0, "total": 0},
            "execution_time_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "cached": True,
        }
        return result

    start_loc = geocode_us_location(start_input)
    finish_loc = geocode_us_location(finish_input)
    geocoding_calls = start_loc.external_calls_made + finish_loc.external_calls_made

    route = fetch_driving_route(
        start_loc.latitude,
        start_loc.longitude,
        finish_loc.latitude,
        finish_loc.longitude,
    )
    routing_calls = route.external_calls_made

    projected_stations, effective_corridor = project_stations_onto_route(
        route.coordinates_lon_lat,
        total_distance_miles=route.distance_miles,
        corridor_miles=corridor_miles,
        max_range_miles=settings.VEHICLE_MAX_RANGE_MILES,
    )

    opt = optimize_fuel_stops(
        projected_stations,
        total_distance_miles=route.distance_miles,
        max_range_miles=settings.VEHICLE_MAX_RANGE_MILES,
        mpg=settings.VEHICLE_MPG,
        initial_tank_gallons=initial_fuel_gallons,
        corridor_miles_used=effective_corridor,
        stop_penalty_usd=stop_penalty_usd,
    )

    geojson_map = _build_geojson_map(start_loc, finish_loc, route, opt)

    fuel_stops_payload = [
        {
            "stop_number": idx,
            "opis_id": stop.station.opis_id,
            "name": stop.station.name,
            "address": stop.station.address,
            "city": stop.station.city,
            "state": stop.station.state,
            "latitude": stop.station.latitude,
            "longitude": stop.station.longitude,
            "retail_price_per_gallon": round(stop.station.retail_price, 4),
            "mile_marker": stop.mile_marker,
            "distance_from_route_miles": stop.distance_from_route_miles,
            "gallons_purchased": stop.gallons_purchased,
            "fuel_cost_usd": stop.fuel_cost,
            "tank_gallons_on_arrival": stop.tank_gallons_on_arrival,
            "tank_gallons_on_departure": stop.tank_gallons_on_departure,
        }
        for idx, stop in enumerate(opt.fuel_stops, start=1)
    ]

    cheapest_station_payload = None
    if opt.cheapest_station_on_route is not None:
        cs = opt.cheapest_station_on_route
        cheapest_station_payload = {
            "opis_id": cs.station.opis_id,
            "name": cs.station.name,
            "city": cs.station.city,
            "state": cs.station.state,
            "retail_price_per_gallon": round(cs.station.retail_price, 4),
            "mile_marker": round(cs.mile_marker, 2),
        }

    full_response: dict[str, Any] = {
        "start": {
            "query": start_loc.query,
            "display_name": start_loc.display_name,
            "latitude": round(start_loc.latitude, 6),
            "longitude": round(start_loc.longitude, 6),
            "source": start_loc.source,
        },
        "finish": {
            "query": finish_loc.query,
            "display_name": finish_loc.display_name,
            "latitude": round(finish_loc.latitude, 6),
            "longitude": round(finish_loc.longitude, 6),
            "source": finish_loc.source,
        },
        "route": {
            "distance_miles": round(route.distance_miles, 2),
            "duration_minutes": round(route.duration_minutes, 1),
            "duration_human": _format_duration(route.duration_minutes),
            "encoded_polyline": route.encoded_polyline,
            "map_url": map_url,
        },
        "fuel_summary": {
            "vehicle_max_range_miles": opt.vehicle_max_range_miles,
            "vehicle_mpg": opt.vehicle_mpg,
            "tank_capacity_gallons": opt.tank_capacity_gallons,
            "initial_tank_gallons": opt.initial_tank_gallons,
            "total_gallons_consumed": opt.total_gallons_consumed,
            "total_gallons_purchased_at_stops": opt.total_gallons_purchased_at_stops,
            "total_fuel_cost_at_stops_usd": opt.total_fuel_cost_at_stops,
            "total_trip_fuel_cost_usd": opt.total_trip_fuel_cost,
            "initial_fuel_reference_price_usd": (
                round(opt.initial_fuel_reference_price, 4)
                if opt.initial_fuel_reference_price is not None
                else None
            ),
            "stops_count": len(fuel_stops_payload),
            "candidate_stations_considered": opt.candidate_stations_considered,
            "corridor_miles_used": opt.corridor_miles_used,
            "cheapest_station_on_route": cheapest_station_payload,
            "currency": "USD",
        },
        "fuel_stops": fuel_stops_payload,
        "map": geojson_map,
        "meta": {
            "external_api_calls": {
                "geocoding": geocoding_calls,
                "routing": routing_calls,
                "total": geocoding_calls + routing_calls,
            },
            "execution_time_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "cached": False,
        },
    }

    cache.set(plan_cache_key, full_response, timeout=1800)

    if not include_geometry:
        return _strip_geometry(full_response)
    return full_response


def _strip_geometry(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the plan payload with the heavy route LineString coordinates omitted."""
    copy_payload = dict(payload)
    route_copy = dict(copy_payload["route"])
    route_copy.pop("encoded_polyline", None)
    copy_payload["route"] = route_copy

    map_copy = dict(copy_payload["map"])
    map_copy["features"] = [
        feat
        for feat in map_copy["features"]
        if feat.get("properties", {}).get("feature_type") != "route"
    ]
    copy_payload["map"] = map_copy
    return copy_payload
